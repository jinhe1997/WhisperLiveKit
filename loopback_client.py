#!/usr/bin/env python
"""Windows WASAPI-loopback capture client for the meeting-subtitle system.

Captures *system playback audio* (whatever you hear -- YouTube, a Zoom call,
etc.) via WASAPI loopback, resamples it to 16 kHz mono PCM, and streams it to a
WhisperLiveKit server's ``/asr`` WebSocket. The server must be started with
``--pcm-input`` (raw PCM, no ffmpeg needed) and ``--target-language`` for
translation. The transcription + translation the server returns are rendered
live in this console.

Loopback captures the audio *render endpoint*, so it works even with headphones
(unlike a microphone) and never picks up room noise.

Usage (run in its own terminal, with the Python that has whisperlivekit
installed -- e.g. ``py -3``):

    py -3 loopback_client.py --list          # list capture/loopback devices
    py -3 loopback_client.py --check         # 5s level meter: verify non-silence
    py -3 loopback_client.py                 # stream to ws://localhost:8000/asr
    py -3 loopback_client.py --server ws://192.168.1.5:8000/asr --device 21

Verify capture FIRST with --check while a video is playing (spec.md §5: "先驗證
能錄到非靜音"). If it reports silence, pick the right device with --list/--device.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import threading
import time

import numpy as np

TARGET_RATE = 16000  # WhisperLiveKit --pcm-input expects 16 kHz mono s16le
_librosa = None


def _enable_ansi() -> None:
    """Enable ANSI/VT escape processing on the Windows console (best effort)."""
    try:
        import ctypes

        k = ctypes.windll.kernel32
        k.SetConsoleMode(k.GetStdHandle(-11), 7)  # ENABLE_*_PROCESSING | VT
    except Exception:
        pass


def _resample_to_16k(mono_f32: np.ndarray, in_rate: int) -> np.ndarray:
    global _librosa
    if in_rate == TARGET_RATE:
        return mono_f32
    if _librosa is None:
        import librosa  # heavy import, done once

        _librosa = librosa
    return _librosa.resample(mono_f32, orig_sr=in_rate, target_sr=TARGET_RATE)


def to_pcm16_16k(data: bytes, in_rate: int, channels: int) -> bytes:
    """int16 interleaved capture bytes -> 16 kHz mono s16le bytes."""
    arr = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    if channels > 1:
        arr = arr.reshape(-1, channels).mean(axis=1)
    arr /= 32768.0
    arr = _resample_to_16k(arr, in_rate)
    return (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def find_loopback_device(p, explicit_index=None):
    import pyaudiowpatch as pyaudio

    if explicit_index is not None:
        return p.get_device_info_by_index(explicit_index)
    wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    default_out = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
    if default_out.get("isLoopbackDevice"):
        return default_out
    for lb in p.get_loopback_device_info_generator():
        if default_out["name"] in lb["name"]:
            return lb
    raise RuntimeError(
        "No WASAPI loopback device found for the default output. "
        "Run with --list and pass --device <index>."
    )


def open_stream(p, dev):
    import pyaudiowpatch as pyaudio

    rate = int(dev["defaultSampleRate"])
    channels = int(dev["maxInputChannels"])
    stream = p.open(
        format=pyaudio.paInt16,
        channels=channels,
        rate=rate,
        input=True,
        input_device_index=int(dev["index"]),
        frames_per_buffer=max(rate // 10, 512),
    )
    return stream, rate, channels


def cmd_list(p):
    import pyaudiowpatch as pyaudio

    wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    default_out = wasapi["defaultOutputDevice"]
    print("WASAPI loopback devices (index: name):")
    for lb in p.get_loopback_device_info_generator():
        star = "  <- default output" if lb["index"] == default_out else ""
        print(f"  {lb['index']:>3}: {lb['name']}  [{int(lb['defaultSampleRate'])} Hz, "
              f"{int(lb['maxInputChannels'])} ch]{star}")


def cmd_check(p, dev, seconds):
    stream, rate, channels = open_stream(p, dev)
    print(f"Capturing {seconds}s from: {dev['name']}  [{rate} Hz, {channels} ch]")
    print("Play some audio now...")
    peak = 0.0
    sq = 0.0
    n = 0
    try:
        for _ in range(int(seconds * 10)):
            data = stream.read(rate // 10, exception_on_overflow=False)
            arr = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
            if arr.size:
                peak = max(peak, float(np.max(np.abs(arr))))
                sq += float(np.sum(arr * arr))
                n += arr.size
    finally:
        stream.stop_stream()
        stream.close()
    rms = math.sqrt(sq / n) if n else 0.0
    peak_db = 20 * math.log10(peak) if peak > 0 else -120.0
    rms_db = 20 * math.log10(rms) if rms > 0 else -120.0
    print(f"peak={peak_db:6.1f} dBFS   rms={rms_db:6.1f} dBFS")
    if peak_db < -60:
        print("=> SILENCE. Nothing is playing on this device, or it's the wrong one "
              "(try --list / --device).")
    else:
        print("=> OK, capturing audio. You can now run without --check to stream.")


def _render(front, printed_state):
    _CLR = "\033[2J\033[H"
    rows = []
    for ln in front.get("lines", []):
        text = (ln.get("text") or "").strip()
        if not text:
            continue
        lang = ln.get("detected_language") or "?"
        tr = ln.get("translation")
        if isinstance(tr, dict):
            tr = tr.get("text", "")
        tr = (tr or "").strip()
        rows.append(f"[{lang}] {text}")
        if tr:
            rows.append(f"      → {tr}")
    buf = (front.get("buffer_transcription") or "").strip()
    btr = (front.get("buffer_translation") or "").strip()
    if buf:
        rows.append(f"[..] {buf}")
    if btr:
        rows.append(f"      → {btr}")
    sys.stdout.write(_CLR + "\n".join(rows[-24:]) + "\n")
    sys.stdout.flush()


def _recv_loop(ws, stop):
    from websockets.exceptions import ConnectionClosed

    state = {}
    while not stop.is_set():
        try:
            msg = ws.recv(timeout=1)
        except TimeoutError:
            continue
        except ConnectionClosed:
            break
        try:
            data = json.loads(msg)
        except (ValueError, TypeError):
            continue
        if data.get("type") in ("config", "ready_to_stop"):
            continue
        _render(data, state)


def cmd_stream(p, dev, server_url):
    from websockets.sync.client import connect

    stream, rate, channels = open_stream(p, dev)
    print(f"Streaming {dev['name']} [{rate} Hz, {channels} ch] -> {server_url}")
    print("Ctrl+C to stop.\n")
    ws = connect(server_url, max_size=None, open_timeout=10)
    stop = threading.Event()
    recv_thread = threading.Thread(target=_recv_loop, args=(ws, stop), daemon=True)
    recv_thread.start()
    try:
        while True:
            data = stream.read(rate // 10, exception_on_overflow=False)
            ws.send(to_pcm16_16k(data, rate, channels))
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        stop.set()
        try:
            ws.close()
        except Exception:
            pass
        stream.stop_stream()
        stream.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="WASAPI-loopback capture client for WhisperLiveKit.")
    ap.add_argument("--server", default="ws://localhost:8000/asr",
                    help="WhisperLiveKit /asr WebSocket URL (server must run with --pcm-input).")
    ap.add_argument("--device", type=int, default=None,
                    help="Explicit loopback device index (see --list). Default: default output's loopback.")
    ap.add_argument("--list", action="store_true", help="List loopback devices and exit.")
    ap.add_argument("--check", action="store_true", help="Capture briefly and report the audio level, then exit.")
    ap.add_argument("--seconds", type=float, default=5.0, help="Duration for --check (default 5).")
    args = ap.parse_args(argv)

    try:
        import pyaudiowpatch as pyaudio
    except ImportError:
        print("PyAudioWPatch is required:  py -3 -m pip install PyAudioWPatch", file=sys.stderr)
        return 2

    _enable_ansi()
    with pyaudio.PyAudio() as p:
        if args.list:
            cmd_list(p)
            return 0
        dev = find_loopback_device(p, args.device)
        if args.check:
            cmd_check(p, dev, args.seconds)
            return 0
        cmd_stream(p, dev, args.server)
    return 0


if __name__ == "__main__":
    sys.exit(main())
