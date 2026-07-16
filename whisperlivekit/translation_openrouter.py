"""OpenRouter translation backend: batch LLM translation over HTTP.

This is the project-specific translation stage for the real-time meeting
subtitle system (see ``spec.md`` §9 改造 1). It plugs into the SAME
duck-typed contract as ``nllw.OnlineTranslation`` and
``translation_alignatt.AlignAttTranslationClient``:

- ``insert_tokens(items)``: committed ASRTokens (``HypothesisTail`` snapshots
  are ignored -- we translate only committed text, which is cheaper and avoids
  re-translating an unstable tail);
- ``process()`` -> ``(Translation | None, TimedText buffer)``: called from a
  worker thread (``asyncio.to_thread``), so a blocking HTTP call is fine.
  Translates every *completed sentence* accumulated so far in one OpenRouter
  request and returns it as a validated segment. The in-progress (unpunctuated)
  tail stays buffered until it is completed or a boundary flushes it;
- ``validate_buffer_and_reset()``: silence / speaker boundary -- flush whatever
  is buffered (including an unpunctuated tail) as a final;
- ``insert_silence(duration)``: no-op.

Why batch instead of streaming: OpenRouter's chat/completions is a batch API.
``get_all_from_queue`` never batches tokens across a silence boundary, so the
sentences drained in a single ``process()`` call are temporally contiguous and
safe to translate (and display) together. Translation never kills the session:
any error is logged once and yields empty output so transcription keeps flowing.

The core ``translate()`` helper already accepts a *list* of target languages
and returns a ``{lang: text}`` map, so the milestone-2 broadcast layer can ask
one call for all languages at once; milestone-1 wires a single target.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from whisperlivekit.timed_objects import ASRToken, HypothesisTail, TimedText, Translation

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "openai/gpt-4o-mini"
DEFAULT_TIMEOUT = 15.0
DEFAULT_MAX_RETRIES = 1
# ASR frequently omits sentence-final punctuation (small models, CJK, mid-meeting
# monologue), so a purely punctuation/silence-triggered flush can leave long runs
# untranslated. Flush a punctuation-less run once it reaches this many committed
# tokens so translation always makes forward progress.
MAX_BUFFER_TOKENS = 12

# Human-readable names help the LLM; unknown codes fall back to the raw code.
LANGUAGE_NAMES: Dict[str, str] = {
    "zh-TW": "Traditional Chinese (繁體中文, never Simplified)",
    "zh-Hant": "Traditional Chinese (繁體中文, never Simplified)",
    "zho_Hant": "Traditional Chinese (繁體中文, never Simplified)",
    "zh-CN": "Simplified Chinese (简体中文)",
    "ja": "Japanese (日本語)",
    "en": "English",
    "ko": "Korean (한국어)",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
}


def _language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code)


def _dotenv_value(key: str, path: str = ".env") -> Optional[str]:
    """Best-effort read of ``key`` from a ``.env`` file in the CWD.

    The server does not auto-load ``.env`` (no python-dotenv dependency), so
    this lets the documented ``.env`` file work without adding one. Real shell
    environment variables always take precedence over this fallback.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if k.strip() == key:
                    return v.strip().strip('"').strip("'")
    except OSError:
        return None
    return None


def extract_json_object(raw: str) -> Dict[str, Any]:
    """Defensively pull a JSON object out of an LLM response.

    Handles the common failure modes: markdown code fences, a language tag
    after the fence, and leading/trailing prose. Returns ``{}`` when nothing
    parseable is found (the caller treats that as "no translation").
    """
    if not raw:
        return {}
    # Prefer the substring spanning the outermost braces -- this transparently
    # strips ```json fences and any surrounding commentary.
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            obj = json.loads(raw[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except (ValueError, TypeError):
            pass
    try:
        obj = json.loads(raw.strip())
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError):
        return {}


def load_glossary(path: Optional[str]) -> Dict[str, Any]:
    """Load a terminology glossary from a JSON file. Format:
    ``{"term": "translation"}`` or ``{"term": {"zh-TW": "...", "ja": "..."}}``."""
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        logger.warning("Could not load glossary %r: %s", path, e)
        return {}


def build_messages(text: str, target_langs: List[str], context_text: str = "",
                   history: Optional[List[str]] = None,
                   glossary: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """Build the chat messages requesting a JSON {lang: translation} map.

    ``history`` = recent preceding source lines (context, not re-translated).
    ``glossary`` = {term: translation | {lang: translation}} enforced terms.
    """
    key_lines = "\n".join(f'  "{code}": {_language_name(code)}' for code in target_langs)
    extra = []
    if glossary:
        gl = []
        for term, val in glossary.items():
            if isinstance(val, dict):
                gl.append(f'  "{term}" -> ' + ", ".join(f"{l}: {t}" for l, t in val.items()))
            else:
                gl.append(f'  "{term}" -> {val}')
        extra.append("Terminology glossary -- ALWAYS translate these terms exactly as specified:\n"
                     + "\n".join(gl))
    if context_text:
        extra.append(f"Domain context: {context_text}")
    if history:
        prev = "\n".join(f"  - {h}" for h in history if h)
        if prev:
            extra.append("Preceding lines already shown (context only -- do NOT translate or repeat "
                         "them; use them to keep pronouns, terminology and tone consistent):\n" + prev)
    context_block = ("\n\n" + "\n\n".join(extra) + "\n") if extra else ""
    system = (
        "You are a professional real-time meeting subtitle translator. "
        "Translate the user's text faithfully, concisely and naturally into the "
        "requested languages.\n"
        "Output ONLY a compact JSON object -- no markdown, no code fences, no "
        "commentary before or after.\n"
        "The JSON keys MUST be exactly these language codes, mapped to the "
        "translation in that language:\n"
        f"{key_lines}\n"
        "Each value MUST be written in ITS OWN language only -- the English field "
        "in English, the Japanese field in Japanese, etc. Never copy the source "
        "text into another language's field.\n"
        "For any Traditional Chinese target, always use Traditional characters "
        "(繁體中文), never Simplified.\n"
        "Preserve proper nouns and meaning; do not add, omit or explain. "
        "If the input is empty or untranslatable, use empty strings."
        f"{context_block}"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": text},
    ]


class OpenRouterEngine:
    """Server-wide handle: connection settings shared by all sessions.

    Mirrors ``AlignAttRemoteEngine`` -- ``new_session(target_language)`` returns
    a per-session translator. The API key is read from the ``OPENROUTER_API_KEY``
    environment variable unless passed explicitly; a missing key fails loudly at
    startup rather than silently per request.
    """

    def __init__(
        self,
        *,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        source_language: str = "auto",
        context_text: str = "",
        glossary: Optional[Dict[str, Any]] = None,
        confidential: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        referer: Optional[str] = None,
        title: Optional[str] = None,
    ):
        self.model = model or DEFAULT_MODEL
        self.api_key = api_key or os.environ.get("OPENROUTER_API_KEY") or _dotenv_value("OPENROUTER_API_KEY")
        if not self.api_key:
            raise ValueError(
                "OpenRouter translation requires an API key. Set the "
                "OPENROUTER_API_KEY environment variable (see .env.example)."
            )
        self.base_url = base_url or DEFAULT_BASE_URL
        # Confidential mode (enterprise-cloud-backends-spec §6): text must not go
        # to a public third party. Refuse the public OpenRouter endpoint; require
        # an enterprise OpenAI-compatible endpoint (e.g. Azure OpenAI) instead.
        if confidential and "openrouter.ai" in self.base_url:
            raise ValueError(
                "Confidential mode forbids the public OpenRouter endpoint. Set "
                "--openrouter-base-url to your enterprise OpenAI-compatible endpoint "
                "(e.g. Azure OpenAI) and use its key."
            )
        self.confidential = confidential
        self.source_language = source_language
        self.context_text = context_text or ""
        self.glossary = glossary or {}
        self.timeout = timeout
        self.max_retries = max_retries
        self.referer = referer or os.environ.get("OPENROUTER_REFERER")
        self.title = title or os.environ.get("OPENROUTER_TITLE") or "WhisperLiveKit Meeting Subtitles"

    def new_session(self, target_language: str) -> "OpenRouterTranslationClient":
        return OpenRouterTranslationClient(self, target_language)

    def translate(self, text: str, target_langs: List[str],
                  history: Optional[List[str]] = None) -> Dict[str, str]:
        """Translate ``text`` into each of ``target_langs``.

        ``history`` = recent preceding source lines passed as context for
        coherence. Returns a ``{lang: translation}`` map. On any failure returns
        ``{}`` so the caller degrades to "original only" instead of crashing.
        """
        text = (text or "").strip()
        if not text or not target_langs:
            return {}
        body = json.dumps({
            "model": self.model,
            "messages": build_messages(text, target_langs, self.context_text, history, self.glossary),
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "X-Title": self.title,
        }
        if self.referer:
            headers["HTTP-Referer"] = self.referer

        last_err: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                req = urllib.request.Request(self.base_url, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                content = payload["choices"][0]["message"]["content"]
                parsed = extract_json_object(content)
                # Keep only requested keys, coerce to str.
                return {lang: str(parsed.get(lang, "")).strip() for lang in target_langs}
            except (urllib.error.URLError, urllib.error.HTTPError, KeyError, ValueError, TimeoutError) as exc:
                last_err = exc
                if attempt < self.max_retries:
                    continue
        logger.warning(
            "OpenRouter translation failed (%s: %s); returning original only for this segment.",
            type(last_err).__name__ if last_err else "error", last_err,
        )
        return {}


class OpenRouterTranslationClient:
    """One per-session translator (sync, driven from the translation thread)."""

    # We translate only committed text, so we never want the unstable tail.
    wants_hypothesis_tail: bool = False

    def __init__(self, engine: OpenRouterEngine, target_language: str):
        self.engine = engine
        self.target_language = target_language
        self._utterance: List[ASRToken] = []          # in-progress (unpunctuated) tail
        self._pending_finals: List[List[ASRToken]] = []  # completed sentences awaiting translation
        self._last_end: Optional[float] = None
        self.max_buffer_tokens: int = MAX_BUFFER_TOKENS

    # ------------------------------------------------------------------
    # duck-typed contract (mirrors nllw.OnlineTranslation)
    # ------------------------------------------------------------------

    def insert_tokens(self, items: List[Any]) -> None:
        for item in items:
            if isinstance(item, HypothesisTail):
                continue
            if not isinstance(item, ASRToken):
                continue
            self._utterance.append(item)
            if item.has_punctuation():
                self._pending_finals.append(self._utterance)
                self._utterance = []

    def process(self) -> Tuple[Optional[Translation], TimedText]:
        try:
            # 1) Completed sentences (terminal punctuation) translate immediately.
            if self._pending_finals:
                units = self._pending_finals
                self._pending_finals = []
                tokens = [t for unit in units for t in unit]
                return self._translate_tokens(tokens), TimedText()
            # 2) Safety net: flush a long punctuation-less run in clause-sized
            #    chunks so continuous speech keeps producing translations even
            #    when the ASR never emits a sentence-final mark or a silence.
            if len(self._utterance) >= self.max_buffer_tokens:
                tokens = self._utterance
                self._utterance = []
                return self._translate_tokens(tokens), TimedText()
            return None, TimedText()
        except Exception as exc:  # translation must never kill the session
            logger.warning("OpenRouter process() failed: %s", exc)
            return None, TimedText()

    def validate_buffer_and_reset(self) -> Tuple[Translation, TimedText]:
        """Silence / speaker boundary: flush everything buffered as a final."""
        try:
            units = list(self._pending_finals)
            if self._utterance:
                units.append(self._utterance)
            self._pending_finals = []
            self._utterance = []
            tokens = [t for unit in units for t in unit]
            if not tokens:
                fallback = self._last_end or 0.0
                return Translation(start=fallback, end=fallback, text=""), TimedText()
            return self._translate_tokens(tokens), TimedText()
        except Exception as exc:
            logger.warning("OpenRouter validate_buffer_and_reset() failed: %s", exc)
            return Translation(text=""), TimedText()

    def insert_silence(self, duration: float) -> None:
        return None

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _translate_tokens(self, tokens: List[ASRToken]) -> Translation:
        # Raw concat faithfully reconstructs spacing for both spaced (en/fr) and
        # non-spaced (zh/ja) source scripts, since Whisper tokens carry their own
        # leading space where appropriate.
        text = "".join(token.text for token in tokens if token.text).strip()
        start = tokens[0].start
        end = tokens[-1].end
        if not text:
            return Translation(start=start, end=end, text="")
        result = self.engine.translate(text, [self.target_language])
        translated = (result.get(self.target_language) or "").strip()
        self._last_end = end
        return Translation(start=start, end=end, text=translated)
