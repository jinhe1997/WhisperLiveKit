"""Broadcast hub for the meeting-subtitle system (spec.md §9 改造 2).

WhisperLiveKit's ``/asr`` is 1:1 -- the audio producer is also the sole viewer.
A meeting needs **1 audio producer + N read-only viewers**, each choosing a
language. This module adds that fan-out layer, decoupled from the core pipeline:

- one PRODUCER streams audio to ``/produce`` -> ASR; each confirmed line is
  translated to ALL broadcast languages in one OpenRouter call and published;
- many VIEWERS connect to ``/live`` (read-only) and render the language they pick.

The multi-language translation happens here in the broadcast layer (calling the
OpenRouter engine directly with every target language), so the core single-target
translation pipeline is left untouched.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


def parse_languages(spec: str) -> List[str]:
    """Parse a comma-separated language list, preserving order, de-duplicated."""
    seen = []
    for part in (spec or "").split(","):
        code = part.strip()
        if code and code not in seen:
            seen.append(code)
    return seen


class BroadcastHub:
    """Fan-out of translated subtitle lines to a pool of read-only viewers.

    Keeps a bounded backlog so late-joining viewers get recent context. All
    mutation is guarded by an async lock; a viewer whose send fails is dropped.
    """

    def __init__(self, languages: List[str], history_limit: int = 200):
        self.languages = languages
        self._viewers: set = set()
        self._history: List[Dict[str, Any]] = []
        self._history_limit = history_limit
        self._transcript: Dict[str, Dict[str, Any]] = {}  # id -> final line (full record)
        self._lock = asyncio.Lock()

    async def add_viewer(self, ws) -> List[Dict[str, Any]]:
        """Register a viewer; return the current backlog to replay to it."""
        async with self._lock:
            self._viewers.add(ws)
            return list(self._history)

    async def remove_viewer(self, ws) -> None:
        async with self._lock:
            self._viewers.discard(ws)

    async def publish(self, message: Dict[str, Any], store: bool = True) -> None:
        """Fan out to every viewer; ``store=False`` skips the backlog (used for
        the transient in-progress "preview" line so it isn't replayed later)."""
        async with self._lock:
            if store:
                self._history.append(message)
                if len(self._history) > self._history_limit:
                    self._history = self._history[-self._history_limit:]
                # Accumulate the full meeting transcript (upsert by line id).
                if message.get("type") == "line" and message.get("id") is not None:
                    self._transcript[message["id"]] = message
            viewers = list(self._viewers)
        dead = []
        for ws in viewers:
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self._viewers.discard(ws)

    def transcript(self) -> List[Dict[str, Any]]:
        """Full ordered list of finalized lines for this session (for export)."""
        return list(self._transcript.values())

    async def reset(self) -> None:
        """Clear the transcript and backlog -- start a fresh meeting record."""
        async with self._lock:
            self._transcript = {}
            self._history = []

    @property
    def viewer_count(self) -> int:
        return len(self._viewers)
