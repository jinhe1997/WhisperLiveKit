"""Tests for the OpenRouter translation backend against an in-process fake API.

The fake speaks the OpenAI/OpenRouter chat-completions shape with a
deterministic translator: it reads the requested language codes out of the
system prompt and returns each mapped to the UPPERCASED source text. This
exercises the real code path (urllib POST, defensive JSON parse, the
accumulate-sentence -> translate contract) without any network or mocks,
mirroring tests/test_translation_alignatt.py.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from whisperlivekit.timed_objects import ASRToken, Translation
from whisperlivekit.translation_openrouter import (
    OpenRouterEngine,
    OpenRouterTranslationClient,
    build_messages,
    extract_json_object,
)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence the default stderr logging
        pass

    def do_POST(self):
        cfg = self.server.cfg
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        cfg["requests"].append(body)

        if cfg["mode"] == "error":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"boom")
            return

        messages = body.get("messages", [])
        system = next((m["content"] for m in messages if m["role"] == "system"), "")
        user = next((m["content"] for m in messages if m["role"] == "user"), "")
        codes = re.findall(r'"([\w-]+)":', system)
        result = {code: user.upper() for code in codes}
        content = json.dumps(result, ensure_ascii=False)
        if cfg["mode"] == "fenced":
            content = "Sure, here you go:\n```json\n" + content + "\n```"

        payload = {"choices": [{"message": {"content": content}}]}
        data = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class FakeOpenRouter:
    """Minimal OpenRouter chat-completions endpoint on a background thread."""

    def __init__(self, mode: str = "ok"):
        self._srv = HTTPServer(("127.0.0.1", 0), _Handler)
        self._srv.cfg = {"mode": mode, "requests": []}
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/v1/chat/completions"

    @property
    def requests(self) -> list:
        return self._srv.cfg["requests"]

    def set_mode(self, mode: str) -> None:
        self._srv.cfg["mode"] = mode

    def stop(self) -> None:
        self._srv.shutdown()
        self._thread.join(timeout=5)


@pytest.fixture()
def server():
    srv = FakeOpenRouter()
    yield srv
    srv.stop()


def token(text: str, start: float, end: float) -> ASRToken:
    return ASRToken(start=start, end=end, text=text)


def make_client(server: FakeOpenRouter, target: str = "zh-TW") -> OpenRouterTranslationClient:
    engine = OpenRouterEngine(
        model="test/model", api_key="test-key", base_url=server.url, source_language="auto",
    )
    return engine.new_session(target)


# ---------------------------------------------------------------------------
# Pure helpers (no network)
# ---------------------------------------------------------------------------

def test_extract_json_object_handles_fences_and_prose():
    assert extract_json_object('{"zh-TW": "你好"}') == {"zh-TW": "你好"}
    assert extract_json_object('```json\n{"en": "hi"}\n```') == {"en": "hi"}
    assert extract_json_object('Sure! {"en": "hi"} hope it helps') == {"en": "hi"}
    assert extract_json_object("no json here at all") == {}
    assert extract_json_object("") == {}


def test_build_messages_requests_exact_keys():
    messages = build_messages("hello", ["zh-TW", "ja"])
    assert len(messages) == 2
    assert messages[0]["role"] == "system"
    assert '"zh-TW"' in messages[0]["content"]
    assert '"ja"' in messages[0]["content"]
    assert messages[1] == {"role": "user", "content": "hello"}


def test_build_messages_includes_glossary_and_history():
    messages = build_messages(
        "the gobo is stuck", ["zh-TW"],
        history=["Let's check the lighting.", "The rig looks fine."],
        glossary={"gobo": {"zh-TW": "圖案片"}},
    )
    sys = messages[0]["content"]
    assert "gobo" in sys and "圖案片" in sys           # glossary term enforced
    assert "The rig looks fine." in sys                  # preceding context included
    assert messages[1]["content"] == "the gobo is stuck"


def test_load_glossary(tmp_path):
    from whisperlivekit.translation_openrouter import load_glossary
    p = tmp_path / "g.json"
    p.write_text(json.dumps({"gobo": "圖案片"}), encoding="utf-8")
    assert load_glossary(str(p)) == {"gobo": "圖案片"}
    assert load_glossary("") == {}
    assert load_glossary(str(tmp_path / "missing.json")) == {}


def test_confidential_mode_forbids_public_openrouter():
    with pytest.raises(ValueError, match="[Cc]onfidential"):
        OpenRouterEngine(api_key="k",
                         base_url="https://openrouter.ai/api/v1/chat/completions",
                         confidential=True)
    # an enterprise OpenAI-compatible endpoint is allowed
    eng = OpenRouterEngine(api_key="k",
                           base_url="https://myco.openai.azure.com/v1/chat/completions",
                           confidential=True)
    assert eng.confidential is True


# ---------------------------------------------------------------------------
# Accumulate-sentence -> translate contract
# ---------------------------------------------------------------------------

def test_incomplete_utterance_is_buffered_not_translated(server):
    client = make_client(server)
    client.insert_tokens([token("Hello", 0.0, 0.4)])  # no terminal punctuation
    validated, buffer = client.process()
    assert validated is None
    assert buffer.text == ""
    assert server.requests == []  # nothing sent until a sentence completes


def test_long_unpunctuated_run_flushes_in_chunks(server):
    from whisperlivekit.translation_openrouter import MAX_BUFFER_TOKENS

    client = make_client(server)
    toks = [token(f" w{i}", i * 0.1, i * 0.1 + 0.1) for i in range(MAX_BUFFER_TOKENS)]
    client.insert_tokens(toks)  # no punctuation, but hits the safety-net threshold
    validated, buffer = client.process()
    assert isinstance(validated, Translation)
    assert validated.text.strip()  # a translation was produced without punctuation
    assert buffer.text == ""


def test_punctuation_triggers_final_translation_with_span(server):
    client = make_client(server)
    client.insert_tokens([token("Hello", 0.0, 0.4), token(" world.", 0.5, 0.9)])
    validated, buffer = client.process()
    assert isinstance(validated, Translation)
    assert validated.text == "HELLO WORLD."
    assert validated.start == 0.0
    assert validated.end == 0.9
    assert buffer.text == ""
    # the request carried the reconstructed source text
    user = server.requests[-1]["messages"][-1]["content"]
    assert user == "Hello world."


def test_validate_flushes_open_utterance(server):
    client = make_client(server)
    client.insert_tokens([token("Goodbye", 1.0, 1.4)])  # no punctuation
    assert client.process()[0] is None
    validated, buffer = client.validate_buffer_and_reset()
    assert validated.text == "GOODBYE"
    assert validated.start == 1.0
    assert validated.end == 1.4
    assert buffer.text == ""


def test_validate_with_nothing_buffered_returns_empty(server):
    client = make_client(server)
    validated, buffer = client.validate_buffer_and_reset()
    assert validated.text == ""
    assert buffer.text == ""
    assert server.requests == []


def test_fenced_llm_response_is_parsed(server):
    server.set_mode("fenced")
    client = make_client(server, target="en")
    client.insert_tokens([token("Hej.", 0.0, 0.5)])
    validated, _ = client.process()
    assert validated.text == "HEJ."


def test_server_error_degrades_to_empty_translation(server, caplog):
    server.set_mode("error")
    client = make_client(server)
    client.insert_tokens([token("Hello.", 0.0, 0.5)])
    with caplog.at_level("WARNING"):
        validated, buffer = client.process()
    # A completed sentence still yields a segment, just with empty text, so the
    # original transcription keeps flowing.
    assert isinstance(validated, Translation)
    assert validated.text == ""
    assert any("OpenRouter translation failed" in r.message for r in caplog.records)


def test_missing_api_key_fails_loudly(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)  # a clean CWD so the .env fallback finds nothing
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        OpenRouterEngine(model="x", base_url="http://localhost", api_key=None)


# ---------------------------------------------------------------------------
# Wiring: factory routing and the AudioProcessor plumbing
# ---------------------------------------------------------------------------

def test_factory_routes_openrouter_engine(server):
    from argparse import Namespace

    from whisperlivekit.core import online_translation_factory
    from whisperlivekit.translation import session_translation_factory

    engine = OpenRouterEngine(model="test/model", api_key="test-key", base_url=server.url)
    args = Namespace(target_language="zh-TW", lan="auto")

    client = online_translation_factory(args, engine)
    assert isinstance(client, OpenRouterTranslationClient)
    assert client.target_language == "zh-TW"

    session_client = session_translation_factory(args, engine, "ja")
    assert isinstance(session_client, OpenRouterTranslationClient)
    assert session_client.target_language == "ja"


def test_translation_processor_plumbing(server):
    """Drive AudioProcessor.translation_processor as a bound coroutine over a
    real queue: tokens in, a Translation segment out."""
    from types import SimpleNamespace

    from whisperlivekit.audio_processor import SENTINEL, AudioProcessor
    from whisperlivekit.timed_objects import State

    processor = SimpleNamespace(
        translation_queue=asyncio.Queue(),
        translation=make_client(server),
        state=State(),
        lock=asyncio.Lock(),
    )

    async def scenario():
        task = asyncio.create_task(AudioProcessor.translation_processor(processor))
        await processor.translation_queue.put(token("Hello", 0.0, 0.4))
        await processor.translation_queue.put(token(" world.", 0.5, 0.9))
        await asyncio.sleep(0.5)
        await processor.translation_queue.put(SENTINEL)
        await asyncio.wait_for(task, timeout=10)

    asyncio.run(scenario())
    assert processor.state.new_translation, "no validated translation produced"
    assert processor.state.new_translation[0].text == "HELLO WORLD."
