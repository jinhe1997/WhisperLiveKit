import asyncio
import hmac
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import FastAPI, File, Form, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from whisperlivekit import AudioProcessor, TranscriptionEngine, get_inline_ui_html, parse_args
from whisperlivekit.config import parse_cors_origins

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logging.getLogger().setLevel(logging.WARNING)
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

config = parse_args()
transcription_engine = None
broadcast_hub = None
broadcast_engine = None
capture_manager = None

# Runtime-editable translation settings (console) persisted to wlk-config.json.
_SETTINGS_FILE = os.path.join(os.getcwd(), "wlk-config.json")
_ui_api_key: Optional[str] = None      # UI-set key (None -> engine reads env/.env)
_ui_glossary: Optional[dict] = None    # UI-set glossary dict (overrides --glossary file)


def _load_settings_into_config():
    """Apply persisted UI settings (wlk-config.json) onto config at startup."""
    global _ui_api_key, _ui_glossary
    try:
        with open(_SETTINGS_FILE, "r", encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        return
    for k in ("openrouter_model", "openrouter_base_url", "openrouter_context",
              "openrouter_context_lines", "broadcast_languages", "confidential"):
        if s.get(k) is not None:
            setattr(config, k, s[k])
    if s.get("api_key"):
        _ui_api_key = s["api_key"]
    if isinstance(s.get("glossary"), dict):
        _ui_glossary = s["glossary"]


def _current_glossary():
    from whisperlivekit.translation_openrouter import load_glossary
    return _ui_glossary if _ui_glossary is not None else load_glossary(getattr(config, "glossary", ""))


def rebuild_broadcast_engine():
    """(Re)build the broadcast translation engine from the current settings."""
    global broadcast_engine
    from whisperlivekit.translation_openrouter import OpenRouterEngine
    try:
        broadcast_engine = OpenRouterEngine(
            model=config.openrouter_model,
            api_key=_ui_api_key,
            base_url=config.openrouter_base_url,
            source_language=config.lan,
            context_text=config.openrouter_context,
            glossary=_current_glossary(),
            confidential=getattr(config, "confidential", False),
        )
    except Exception as e:
        broadcast_engine = None
        logger.warning("Broadcast translation disabled (%s); viewers see original only.", e)


def _save_settings():
    data = {
        "openrouter_model": config.openrouter_model,
        "openrouter_base_url": config.openrouter_base_url,
        "openrouter_context": config.openrouter_context,
        "openrouter_context_lines": getattr(config, "openrouter_context_lines", 3),
        "broadcast_languages": config.broadcast_languages,
        "confidential": getattr(config, "confidential", False),
        "glossary": _ui_glossary or {},
    }
    if _ui_api_key:
        data["api_key"] = _ui_api_key
    try:
        with open(_SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as e:
        logger.warning("Could not save settings: %s", e)

_API_TOKEN = getattr(config, "api_token", None) or os.environ.get("WLK_API_TOKEN") or None


def _token_ok(candidate: Optional[str]) -> bool:
    """No token configured = open server; otherwise constant-time compare."""
    if _API_TOKEN is None:
        return True
    return bool(candidate) and hmac.compare_digest(candidate, _API_TOKEN)


def _bearer_token(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global transcription_engine, broadcast_hub, broadcast_engine, capture_manager
    transcription_engine = TranscriptionEngine(config=config)

    # Broadcast fan-out layer (spec.md §9 改造 2). Its own OpenRouter engine
    # translates each line into every broadcast language, independent of the
    # per-session --target-language pipeline.
    # Persisted console settings (wlk-config.json) override the CLI defaults.
    _load_settings_into_config()
    from whisperlivekit.broadcast import BroadcastHub, parse_languages
    broadcast_hub = BroadcastHub(parse_languages(config.broadcast_languages))
    rebuild_broadcast_engine()

    # Host console can capture system audio in-process and drive /produce.
    from whisperlivekit.capture import CaptureManager
    capture_manager = CaptureManager(f"ws://127.0.0.1:{config.port}/produce")
    yield

app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=parse_cors_origins(config.cors_origins),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/")
async def get():
    from whisperlivekit.console_view import get_landing_html
    return HTMLResponse(get_landing_html())


@app.get("/mic")
async def mic_demo():
    """The original WhisperLiveKit mic demo (personal / self-view starting point)."""
    return HTMLResponse(get_inline_ui_html())


@app.get("/health")
async def health():
    """Health check endpoint."""
    global transcription_engine
    backend = getattr(transcription_engine.config, "backend", "whisper") if transcription_engine else None
    return JSONResponse({
        "status": "ok",
        "backend": backend,
        "ready": transcription_engine is not None,
    })


async def handle_websocket_results(websocket, results_generator, diff_tracker=None):
    """Consumes results from the audio processor and sends them via WebSocket."""
    try:
        async for response in results_generator:
            if diff_tracker is not None:
                await websocket.send_json(diff_tracker.to_message(response))
            else:
                await websocket.send_json(response.to_dict())
        # when the results_generator finishes it means all audio has been processed
        logger.info("Results generator finished. Sending 'ready_to_stop' to client.")
        await websocket.send_json({"type": "ready_to_stop"})
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected while handling results (client likely closed connection).")
    except Exception as e:
        logger.exception(f"Error in WebSocket results handler: {e}")


@app.websocket("/asr")
async def websocket_endpoint(websocket: WebSocket):
    global transcription_engine

    # Authentication (when --api-token / WLK_API_TOKEN is set): accept the
    # token either as a query parameter or an Authorization: Bearer header.
    ws_auth = websocket.headers.get("authorization") or ""
    ws_token = websocket.query_params.get("token") or (
        ws_auth[7:].strip() if ws_auth.lower().startswith("bearer ") else None
    )
    if not _token_ok(ws_token):
        await websocket.close(code=4401, reason="invalid or missing API token")
        logger.warning("WebSocket rejected: invalid or missing API token")
        return

    # Read per-session options from query parameters
    session_language = websocket.query_params.get("language", None)
    mode = websocket.query_params.get("mode", "full")
    session_target_language = websocket.query_params.get("target_language", None)

    audio_processor = AudioProcessor(
        transcription_engine=transcription_engine,
        language=session_language,
        mode=mode,
        target_language=session_target_language,
    )
    await websocket.accept()
    logger.info(
        "WebSocket connection opened.%s%s",
        f" language={session_language}" if session_language else "",
        f" target_language={session_target_language}" if session_target_language else "",
    )
    diff_tracker = None
    if mode == "diff":
        from whisperlivekit.diff_protocol import DiffTracker
        diff_tracker = DiffTracker()
        logger.info("Client requested diff mode")

    try:
        await websocket.send_json({"type": "config", "useAudioWorklet": bool(config.pcm_input), "mode": mode})
    except Exception as e:
        logger.warning(f"Failed to send config to client: {e}")

    results_generator = await audio_processor.create_tasks()
    websocket_task = asyncio.create_task(handle_websocket_results(websocket, results_generator, diff_tracker))

    try:
        while True:
            message = await websocket.receive_bytes()
            await audio_processor.process_audio(message)
    except KeyError as e:
        if 'bytes' in str(e):
            logger.warning("Client has closed the connection.")
        else:
            logger.error(f"Unexpected KeyError in websocket_endpoint: {e}", exc_info=True)
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected by client during message receiving loop.")
    except Exception as e:
        logger.error(f"Unexpected error in websocket_endpoint main loop: {e}", exc_info=True)
    finally:
        logger.info("Cleaning up WebSocket endpoint...")
        if not websocket_task.done():
            websocket_task.cancel()
        try:
            await websocket_task
        except asyncio.CancelledError:
            logger.info("WebSocket results handler task was cancelled.")
        except Exception as e:
            logger.warning(f"Exception while awaiting websocket_task completion: {e}")

        await audio_processor.cleanup()
        logger.info("WebSocket endpoint cleaned up successfully.")


# ---------------------------------------------------------------------------
# Broadcast fan-out: /produce (1 audio source) -> /live (N viewers) + /view UI
# ---------------------------------------------------------------------------

@app.websocket("/produce")
async def produce_endpoint(websocket: WebSocket):
    """Producer: one audio source in; confirmed lines translated to all
    broadcast languages and fanned out to /live viewers. Send audio exactly
    like /asr (raw PCM with --pcm-input). Start the server WITHOUT
    --target-language for broadcast so lines aren't translated twice."""
    global transcription_engine
    if not _token_ok(websocket.query_params.get("token")):
        await websocket.close(code=4401, reason="invalid or missing API token")
        return
    audio_processor = AudioProcessor(transcription_engine=transcription_engine)
    await websocket.accept()
    try:
        await websocket.send_json({"type": "config", "useAudioWorklet": bool(config.pcm_input)})
    except Exception:
        pass
    results = await audio_processor.create_tasks()
    import time as _time

    # Two cooperating tasks over shared per-line state:
    #   pump    -- reacts to ASR updates, publishing the growing original live.
    #   flusher -- a wall-clock timer that translates a line once its text has
    #              been idle ~1s, then publishes the final version. A timer (not
    #              the ASR update cadence, which stops when nothing changes) makes
    #              "line finished -> translate" reliable rather than racy.
    line_state: dict = {}   # key -> dict(text, changed, det, start, end, tr_text, tr_map)
    state_lock = asyncio.Lock()

    async def pump():
        try:
            async for front in results:
                d = front.to_dict()
                lines = d.get("lines", [])
                speech = [l for l in lines
                          if l.get("speaker") != -2 and (l.get("text") or "").strip()]
                async with state_lock:
                    for ln in speech:
                        text = (ln.get("text") or "").strip()
                        key = f"{ln.get('start')}|{ln.get('speaker')}"
                        st = line_state.get(key)
                        if st is None:
                            st = {"text": "", "changed": 0.0,
                                  "last_tx": _time.monotonic(),
                                  "det": ln.get("detected_language"),
                                  "start": ln.get("start"), "end": ln.get("end"),
                                  "tr_text": None, "tr_map": {}}
                            line_state[key] = st
                        if text != st["text"]:
                            st["text"] = text
                            st["changed"] = _time.monotonic()
                            st["end"] = ln.get("end")
                            await broadcast_hub.publish({
                                "type": "line", "id": key, "original": text,
                                "detected_language": st["det"],
                                "start": st["start"], "end": st["end"],
                                "translations": st["tr_map"] if st["tr_text"] == text else {},
                            }, store=False)
                buf = (d.get("buffer_transcription") or "").strip()
                if buf:
                    det = speech[-1].get("detected_language") if speech else None
                    await broadcast_hub.publish(
                        {"type": "preview", "original": buf, "detected_language": det}, store=False)
        except Exception as e:
            logger.warning("Producer pump ended: %s", e)

    async def flusher():
        ctx_text: dict = {}   # line id -> latest original, kept as recent context
        ctx_order: list = []  # ids in finalize order
        try:
            while True:
                await asyncio.sleep(0.7)
                now = _time.monotonic()
                async with state_lock:
                    # Translate a line when it goes idle ~1s, OR (for continuous
                    # speech that never pauses) at least every ~4s so a long
                    # non-stop line still keeps producing translation.
                    todo = [(k, st["text"], st) for k, st in line_state.items()
                            if st["text"] and st["tr_text"] != st["text"]
                            and (now - st["changed"] >= 1.0 or now - st["last_tx"] >= 4.0)]
                for key, text, st in todo:
                    translations = {}
                    if broadcast_engine is not None:
                        n_ctx = int(getattr(config, "openrouter_context_lines", 3) or 0)
                        hist = [ctx_text[i] for i in ctx_order[-n_ctx:] if i != key] if n_ctx else None
                        try:
                            translations = await asyncio.to_thread(
                                broadcast_engine.translate, text, broadcast_hub.languages, hist)
                        except Exception as e:
                            logger.warning("Broadcast translation failed: %s", e)
                    async with state_lock:
                        st["tr_map"] = translations
                        st["tr_text"] = text
                        st["last_tx"] = now
                    ctx_text[key] = text  # remember as context for later lines
                    if key not in ctx_order:
                        ctx_order.append(key)
                    if len(ctx_order) > 40:
                        for d in ctx_order[:-40]:
                            ctx_text.pop(d, None)
                        ctx_order = ctx_order[-40:]
                    await broadcast_hub.publish({
                        "type": "line", "id": key, "original": text,
                        "detected_language": st["det"],
                        "start": st["start"], "end": st["end"],
                        "translations": translations,
                    }, store=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Producer flusher ended: %s", e)

    pump_task = asyncio.create_task(pump())
    flush_task = asyncio.create_task(flusher())
    try:
        while True:
            message = await websocket.receive_bytes()
            await audio_processor.process_audio(message)
    except KeyError as e:
        if 'bytes' not in str(e):
            logger.error(f"Unexpected KeyError in produce_endpoint: {e}", exc_info=True)
    except WebSocketDisconnect:
        logger.info("Producer disconnected.")
    finally:
        for t in (pump_task, flush_task):
            if not t.done():
                t.cancel()
        for t in (pump_task, flush_task):
            try:
                await t
            except Exception:
                pass
        await audio_processor.cleanup()


# --- Text captions in (e.g. Zoom's own live captions read by
# zoom_captions_client.py): skip local ASR, reuse translate + fan-out. ---
_caption_state: dict = {}     # id -> dict(text, speaker, changed, last_tx, tr_text, tr_map)
_caption_ctx: list = []       # recent finalized originals, for translation context
_caption_task: Optional[asyncio.Task] = None


async def _caption_flusher():
    import time as _time
    while True:
        await asyncio.sleep(0.5)
        now = _time.monotonic()
        todo = [(k, st) for k, st in list(_caption_state.items())
                if st["text"] and st["tr_text"] != st["text"]
                and (now - st["changed"] >= 1.2 or now - st["last_tx"] >= 4.0)]
        for key, st in todo:
            text = st["text"]
            translations = {}
            if broadcast_engine is not None:
                n_ctx = int(getattr(config, "openrouter_context_lines", 3) or 0)
                hist = _caption_ctx[-n_ctx:] if n_ctx else None
                try:
                    translations = await asyncio.to_thread(
                        broadcast_engine.translate, text, broadcast_hub.languages, hist)
                except Exception as e:
                    logger.warning("Caption translation failed: %s", e)
            st["tr_text"], st["tr_map"], st["last_tx"] = text, translations, now
            if st["text"] == text:
                _caption_ctx.append(text)
                del _caption_ctx[:-10]
            await broadcast_hub.publish({
                "type": "line", "id": key, "original": text, "speaker": st["speaker"],
                "detected_language": None, "start": st["start"], "end": None,
                "translations": translations,
            }, store=True)
        if len(_caption_state) > 200:
            for k in list(_caption_state)[:-100]:
                _caption_state.pop(k, None)


@app.post("/api/caption")
async def api_caption(request: Request):
    """Body: {"id": str, "text": str, "speaker": str?}. The same id may be
    posted repeatedly as the caption grows; it is translated once idle."""
    global _caption_task
    if not _token_ok(_bearer_token(request)):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    import time as _time
    body = await request.json()
    key, text = str(body.get("id", "")), (body.get("text") or "").strip()
    if not key or not text:
        return JSONResponse({"error": "id and text required"}, status_code=400)
    if _caption_task is None or _caption_task.done():
        _caption_task = asyncio.create_task(_caption_flusher())
    st = _caption_state.get(key)
    now = _time.monotonic()
    if st is None:
        st = _caption_state[key] = {"text": "", "speaker": body.get("speaker"), "changed": now,
                                    "last_tx": now, "tr_text": None, "tr_map": {},
                                    "start": _time.strftime("%H:%M:%S")}
    if text != st["text"]:
        st["text"], st["changed"] = text, now
        await broadcast_hub.publish({
            "type": "line", "id": key, "original": text, "speaker": st["speaker"],
            "detected_language": None, "start": st["start"], "end": None,
            "translations": st["tr_map"],  # keep the previous translation visible while the line grows
        }, store=False)
    return JSONResponse({"ok": True})


@app.websocket("/live")
async def live_endpoint(websocket: WebSocket):
    """Viewer: read-only translated-subtitle stream. Language is chosen in the
    browser (every line carries all languages)."""
    if not _token_ok(websocket.query_params.get("token")):
        await websocket.close(code=4401, reason="invalid or missing API token")
        return
    await websocket.accept()
    backlog = await broadcast_hub.add_viewer(websocket)
    try:
        for msg in backlog:
            await websocket.send_json(msg)
        while True:
            await websocket.receive_text()  # viewers send nothing; this detects disconnect
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.info("Viewer connection closed: %s", e)
    finally:
        await broadcast_hub.remove_viewer(websocket)


@app.get("/view")
async def view_page():
    """Serve the viewer subtitle page (language dropdown + live subtitles)."""
    from whisperlivekit.broadcast_view import get_broadcast_view_html
    langs = broadcast_hub.languages if broadcast_hub else []
    return HTMLResponse(get_broadcast_view_html(langs))


# ---------------------------------------------------------------------------
# Host console: /console (control UI) + /api/* (devices, capture start/stop, status)
# ---------------------------------------------------------------------------

@app.get("/console")
async def console_page():
    """Host control panel: start/stop capture, pick source, watch status."""
    from whisperlivekit.console_view import get_console_html
    return HTMLResponse(get_console_html())


@app.get("/api/devices")
async def api_devices():
    from whisperlivekit.capture import list_loopback_devices
    try:
        return JSONResponse(list_loopback_devices())
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/processes")
async def api_processes():
    """List running processes so the host can capture just one (process mode)."""
    from whisperlivekit.capture import list_audio_processes
    try:
        return JSONResponse(list_audio_processes())
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/capture/start")
async def api_capture_start(device: Optional[str] = None, mode: str = "system", pid: Optional[str] = None):
    if capture_manager is None:
        return JSONResponse({"error": "capture manager not ready"}, status_code=503)
    idx = int(device) if device not in (None, "") else None
    pid_i = int(pid) if pid not in (None, "") else None
    return JSONResponse(capture_manager.start(idx, mode=mode, pid=pid_i))


@app.post("/api/capture/stop")
async def api_capture_stop():
    if capture_manager is None:
        return JSONResponse({"error": "capture manager not ready"}, status_code=503)
    return JSONResponse(capture_manager.stop())


@app.get("/api/status")
async def api_status():
    st = capture_manager.status() if capture_manager else {"capturing": False}
    st["viewers"] = broadcast_hub.viewer_count if broadcast_hub else 0
    st["languages"] = broadcast_hub.languages if broadcast_hub else []
    st["transcript_lines"] = len(broadcast_hub.transcript()) if broadcast_hub else 0
    st["view_url"] = f"http://{_lan_ip()}:{config.port}/view"
    return JSONResponse(st)


def _lan_ip() -> str:
    """Best-effort LAN IP so phones can reach the viewer page (not localhost)."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # no packet is actually sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


@app.get("/api/qr")
async def api_qr(data: str = ""):
    """Return a QR code (SVG) for the given data (e.g. the viewer URL)."""
    import io
    import segno
    buf = io.BytesIO()
    segno.make(data or "http://localhost", error="m").save(
        buf, kind="svg", scale=4, dark="#0b0d10", light="#ffffff", border=2)
    return Response(content=buf.getvalue(), media_type="image/svg+xml")


@app.get("/api/transcript")
async def api_transcript(format: str = "json", lang: Optional[str] = None):
    """Export the current meeting transcript as json / txt / srt."""
    lines = broadcast_hub.transcript() if broadcast_hub else []
    if format == "txt":
        out = []
        for ln in lines:
            out.append(f"[{ln.get('start', '')}] {ln.get('original', '')}")
            for code, txt in (ln.get("translations") or {}).items():
                if txt:
                    out.append(f"    {code}: {txt}")
            out.append("")
        return PlainTextResponse(
            "\n".join(out),
            headers={"Content-Disposition": "attachment; filename=transcript.txt"},
        )
    if format == "srt":
        out = []
        for i, ln in enumerate(lines, 1):
            trs = ln.get("translations") or {}
            text = (trs.get(lang) if lang else "") or ln.get("original", "")
            start = _srt_timestamp(_parse_time_str(ln.get("start", "0:00:00")), "srt")
            end = _srt_timestamp(_parse_time_str(ln.get("end", "0:00:00")), "srt")
            out.append(f"{i}\n{start} --> {end}\n{text}\n")
        return PlainTextResponse(
            "\n".join(out),
            headers={"Content-Disposition": f"attachment; filename=transcript.{lang or 'orig'}.srt"},
        )
    return JSONResponse(lines)


@app.post("/api/transcript/reset")
async def api_transcript_reset():
    if broadcast_hub:
        await broadcast_hub.reset()
    return JSONResponse({"ok": True})


@app.get("/api/settings")
async def api_settings_get():
    """Current translation settings (the API key itself is never returned)."""
    return JSONResponse({
        "openrouter_model": config.openrouter_model,
        "openrouter_base_url": config.openrouter_base_url,
        "openrouter_context": config.openrouter_context,
        "openrouter_context_lines": getattr(config, "openrouter_context_lines", 3),
        "broadcast_languages": config.broadcast_languages,
        "confidential": getattr(config, "confidential", False),
        "glossary": _current_glossary(),
        "has_key": bool(_ui_api_key) or bool(broadcast_engine and getattr(broadcast_engine, "api_key", None)),
        "translation_ready": broadcast_engine is not None,
    })


@app.post("/api/settings")
async def api_settings_post(request: Request):
    """Update translation settings at runtime and persist them to wlk-config.json."""
    global _ui_api_key, _ui_glossary
    body = await request.json()
    if body.get("openrouter_model"):
        config.openrouter_model = str(body["openrouter_model"]).strip()
    if body.get("openrouter_base_url"):
        config.openrouter_base_url = str(body["openrouter_base_url"]).strip()
    if "openrouter_context" in body:
        config.openrouter_context = str(body.get("openrouter_context") or "")
    if "openrouter_context_lines" in body:
        try:
            config.openrouter_context_lines = max(0, int(body["openrouter_context_lines"]))
        except (ValueError, TypeError):
            pass
    if "confidential" in body:
        config.confidential = bool(body["confidential"])
    if body.get("api_key"):
        _ui_api_key = str(body["api_key"]).strip()
    if isinstance(body.get("glossary"), dict):
        _ui_glossary = body["glossary"]
    if body.get("broadcast_languages"):
        config.broadcast_languages = str(body["broadcast_languages"]).strip()
        from whisperlivekit.broadcast import parse_languages
        if broadcast_hub:
            broadcast_hub.languages = parse_languages(config.broadcast_languages)
    rebuild_broadcast_engine()
    _save_settings()
    return JSONResponse({
        "ok": True,
        "translation_ready": broadcast_engine is not None,
        "error": None if broadcast_engine else
                 "translation not ready — check API key / base URL / confidential setting",
    })


# ---------------------------------------------------------------------------
# Deepgram-compatible WebSocket API  (/v1/listen)
# ---------------------------------------------------------------------------

@app.websocket("/v1/listen")
async def deepgram_websocket_endpoint(websocket: WebSocket):
    """Deepgram-compatible live transcription WebSocket."""
    global transcription_engine
    from whisperlivekit.deepgram_compat import handle_deepgram_websocket
    await handle_deepgram_websocket(websocket, transcription_engine, config)


# ---------------------------------------------------------------------------
# OpenAI-compatible REST API  (/v1/audio/transcriptions)
# ---------------------------------------------------------------------------

async def _convert_to_pcm(audio_bytes: bytes) -> bytes:
    """Convert any audio format to PCM s16le mono 16kHz using ffmpeg."""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-i", "pipe:0",
        "-f", "s16le", "-acodec", "pcm_s16le",
        "-ar", "16000", "-ac", "1",
        "-loglevel", "error",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate(input=audio_bytes)
    if proc.returncode != 0:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=f"Audio conversion failed: {stderr.decode().strip()}")
    return stdout


def _parse_time_str(time_str: str) -> float:
    """Parse 'H:MM:SS.cc' to seconds."""
    parts = time_str.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    return float(parts[0])


def _format_openai_response(front_data, response_format: str, language: Optional[str], duration: float) -> dict:
    """Convert FrontData to OpenAI-compatible response."""
    d = front_data.to_dict()
    lines = d.get("lines", [])

    # Combine all speech text (exclude silence segments)
    text_parts = [l["text"] for l in lines if l.get("text") and l.get("speaker", 0) != -2]
    full_text = " ".join(text_parts).strip()

    if response_format == "text":
        return full_text

    # Build segments and words for verbose_json
    segments = []
    words = []
    for i, line in enumerate(lines):
        if line.get("speaker") == -2 or not line.get("text"):
            continue
        start = _parse_time_str(line.get("start", "0:00:00"))
        end = _parse_time_str(line.get("end", "0:00:00"))
        segments.append({
            "id": len(segments),
            "start": round(start, 2),
            "end": round(end, 2),
            "text": line["text"],
        })
        # Split segment text into approximate words with estimated timestamps
        seg_words = line["text"].split()
        if seg_words:
            word_duration = (end - start) / max(len(seg_words), 1)
            for j, word in enumerate(seg_words):
                words.append({
                    "word": word,
                    "start": round(start + j * word_duration, 2),
                    "end": round(start + (j + 1) * word_duration, 2),
                })

    if response_format == "verbose_json":
        return {
            "task": "transcribe",
            "language": language or "unknown",
            "duration": round(duration, 2),
            "text": full_text,
            "words": words,
            "segments": segments,
        }

    if response_format in ("srt", "vtt"):
        lines_out = []
        if response_format == "vtt":
            lines_out.append("WEBVTT\n")
        for i, seg in enumerate(segments):
            start_ts = _srt_timestamp(seg["start"], response_format)
            end_ts = _srt_timestamp(seg["end"], response_format)
            if response_format == "srt":
                lines_out.append(f"{i + 1}")
            lines_out.append(f"{start_ts} --> {end_ts}")
            lines_out.append(seg["text"])
            lines_out.append("")
        return "\n".join(lines_out)

    # Default: json
    return {"text": full_text}


def _srt_timestamp(seconds: float, fmt: str) -> str:
    """Format seconds as SRT (HH:MM:SS,mmm) or VTT (HH:MM:SS.mmm) timestamp."""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int(round((seconds % 1) * 1000))
    sep = "," if fmt == "srt" else "."
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


@app.post("/v1/audio/transcriptions")
async def create_transcription(
    request: Request,
    file: UploadFile = File(...),
    model: str = Form(default=""),
    language: Optional[str] = Form(default=None),
    prompt: str = Form(default=""),
    response_format: str = Form(default="json"),
    timestamp_granularities: Optional[List[str]] = Form(default=None),
):
    """OpenAI-compatible audio transcription endpoint.

    Accepts the same parameters as OpenAI's /v1/audio/transcriptions API.
    The `model` parameter is accepted but ignored (uses the server's configured
    backend); `prompt` is likewise accepted but has no effect.
    """
    global transcription_engine
    from fastapi import HTTPException

    if not _token_ok(_bearer_token(request)):
        raise HTTPException(status_code=401, detail="invalid or missing API token")

    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio file")
    max_upload_mb = 512
    if len(audio_bytes) > max_upload_mb * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail=f"Audio file exceeds the {max_upload_mb} MB upload limit",
        )

    # Convert to PCM for pipeline processing
    pcm_data = await _convert_to_pcm(audio_bytes)
    duration = len(pcm_data) / (16000 * 2)  # 16kHz, 16-bit

    # Process through the full pipeline
    processor = AudioProcessor(
        transcription_engine=transcription_engine,
        language=language,
    )
    # Force PCM input regardless of server config
    processor.is_pcm_input = True

    results_gen = await processor.create_tasks()

    # Collect results in background while feeding audio
    final_result = None

    async def collect():
        nonlocal final_result
        async for result in results_gen:
            final_result = result

    collect_task = asyncio.create_task(collect())

    # Feed audio in chunks (1 second each)
    chunk_size = 16000 * 2  # 1 second of PCM
    for i in range(0, len(pcm_data), chunk_size):
        await processor.process_audio(pcm_data[i:i + chunk_size])

    # Signal end of audio
    await processor.process_audio(b"")

    # Wait for pipeline to finish. The budget scales with the audio length
    # (issue #374: a fixed 120 s silently truncated long files) and can be
    # overridden with --rest-timeout.
    configured = float(getattr(config, "rest_timeout", 0) or 0)
    timeout_sec = configured if configured > 0 else max(120.0, duration * 2.5)
    timed_out = False
    try:
        await asyncio.wait_for(collect_task, timeout=timeout_sec)
    except asyncio.TimeoutError:
        timed_out = True
        logger.warning(
            "Transcription timed out after %.0fs (audio duration %.0fs)",
            timeout_sec,
            duration,
        )
    finally:
        await processor.cleanup()

    if timed_out:
        from fastapi import HTTPException
        raise HTTPException(
            status_code=408,
            detail=(
                f"Transcription did not finish within {timeout_sec:.0f}s "
                f"for {duration:.0f}s of audio. Retry with a longer "
                "--rest-timeout or faster hardware/backend."
            ),
        )

    if final_result is None:
        return JSONResponse({"text": ""})

    result = _format_openai_response(final_result, response_format, language, duration)

    if isinstance(result, str):
        return PlainTextResponse(result)
    return JSONResponse(result)


@app.get("/v1/models")
async def list_models():
    """OpenAI-compatible model listing endpoint."""
    global transcription_engine
    backend = getattr(transcription_engine.config, "backend", "whisper") if transcription_engine else "whisper"
    model_size = getattr(transcription_engine.config, "model_size", "base") if transcription_engine else "base"
    return JSONResponse({
        "object": "list",
        "data": [{
            "id": f"{backend}/{model_size}" if backend != "whisper" else f"whisper-{model_size}",
            "object": "model",
            "owned_by": "whisperlivekit",
        }],
    })


def main():
    """Entry point for the CLI command."""
    import uvicorn

    from whisperlivekit.cli import print_banner

    ssl = bool(config.ssl_certfile and config.ssl_keyfile)
    print_banner(config, config.host, config.port, ssl=ssl)

    uvicorn_kwargs = {
        "app": "whisperlivekit.basic_server:app",
        "host": config.host,
        "port": config.port,
        "reload": False,
        "log_level": "info",
        "lifespan": "on",
    }

    ssl_kwargs = {}
    if config.ssl_certfile or config.ssl_keyfile:
        if not (config.ssl_certfile and config.ssl_keyfile):
            raise ValueError("Both --ssl-certfile and --ssl-keyfile must be specified together.")
        ssl_kwargs = {
            "ssl_certfile": config.ssl_certfile,
            "ssl_keyfile": config.ssl_keyfile,
        }

    if ssl_kwargs:
        uvicorn_kwargs = {**uvicorn_kwargs, **ssl_kwargs}
    if config.forwarded_allow_ips:
        uvicorn_kwargs = {**uvicorn_kwargs, "forwarded_allow_ips": config.forwarded_allow_ips}

    uvicorn.run(**uvicorn_kwargs)

if __name__ == "__main__":
    main()
