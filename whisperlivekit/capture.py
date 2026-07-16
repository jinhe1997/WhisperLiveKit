"""Server-side audio capture for the host console (ui-ux-spec §3.1 +
audio-source-selection-spec).

Two source modes, both feeding the server's own ``/produce`` (which runs
ASR -> translate-all -> broadcast), so the downstream is identical:

- ``system``  -- a WASAPI loopback of an output device (whole-system mix),
  via PyAudioWPatch in callback mode.
- ``process`` -- only one program's audio (e.g. Zoom), via ``proc-tap``
  (``ProcessAudioCapture``, WASAPI process loopback, INCLUDE mode -- captures
  the target pid and its children). Cleaner: no system notification sounds.

Both run on a background thread, resample to 16 kHz mono PCM, and stream to
``/produce``. Silence never blocks (callback + queue with timeout) and stop is
immediate. ``proc-tap`` / ``psutil`` are imported lazily so the server still
runs (system mode) if they are not installed.
"""
from __future__ import annotations

import logging
import queue
import threading
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)
TARGET_RATE = 16000
_librosa = None


def _to_pcm16k(data: bytes, in_rate: int, channels: int, dtype=np.int16) -> Tuple[bytes, np.ndarray]:
    """Interleaved capture bytes (int16 or float32) -> (16k mono s16le, mono float)."""
    global _librosa
    arr = np.frombuffer(data, dtype=dtype).astype(np.float32)
    if dtype == np.int16:
        arr = arr / 32768.0
    if channels > 1:
        arr = arr.reshape(-1, channels).mean(axis=1)
    if in_rate != TARGET_RATE and arr.size:
        if _librosa is None:
            import librosa
            _librosa = librosa
        arr = _librosa.resample(arr, orig_sr=in_rate, target_sr=TARGET_RATE)
    pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    return pcm, arr


def list_loopback_devices() -> List[Dict[str, Any]]:
    """List WASAPI loopback devices (``system`` mode sources)."""
    import pyaudiowpatch as pyaudio
    out: List[Dict[str, Any]] = []
    with pyaudio.PyAudio() as p:
        # A loopback device's index differs from the output device's, so match
        # the default by name (the loopback name contains the output name).
        default_name = None
        try:
            wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_name = p.get_device_info_by_index(wasapi["defaultOutputDevice"]).get("name")
        except Exception:
            pass
        for lb in p.get_loopback_device_info_generator():
            out.append({
                "index": int(lb["index"]),
                "name": lb["name"],
                "rate": int(lb["defaultSampleRate"]),
                "channels": int(lb["maxInputChannels"]),
                "default": bool(default_name and default_name in lb["name"]),
            })
    return out


def list_audio_processes(limit: int = 40) -> List[Dict[str, Any]]:
    """List running processes (pid, name, memory) so the host can pick one to
    capture (``process`` mode). De-duplicated by name (largest instance kept),
    biggest first -- the main apps (Zoom, browsers, ...) float to the top."""
    import psutil
    best: Dict[str, Dict[str, Any]] = {}
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            name = proc.info.get("name")
            mi = proc.info.get("memory_info")
            if not name or mi is None:
                continue
            mem = mi.rss
            cur = best.get(name)
            if cur is None or mem > cur["_mem"]:
                best[name] = {"pid": int(proc.info["pid"]), "name": name,
                              "memory_mb": round(mem / 1e6, 1), "_mem": mem}
        except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, KeyError):
            continue
    items = sorted(best.values(), key=lambda x: x["_mem"], reverse=True)[:limit]
    for it in items:
        it.pop("_mem", None)
    return items


class CaptureManager:
    """Start/stop system- or process-audio capture that feeds /produce."""

    def __init__(self, produce_url: str):
        self.produce_url = produce_url
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.capturing = False
        self.mode = "system"
        self.device_index: Optional[int] = None
        self.device_name = ""
        self.pid: Optional[int] = None
        self.level = 0.0
        self.error = ""

    def status(self) -> Dict[str, Any]:
        return {
            "capturing": self.capturing,
            "mode": self.mode,
            "device_index": self.device_index,
            "device_name": self.device_name,
            "pid": self.pid,
            "level": round(self.level, 4),
            "error": self.error,
        }

    def start(self, device_index: Optional[int] = None, mode: str = "system",
              pid: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            if self.capturing or (self._thread and self._thread.is_alive()):
                return self.status()
            self._stop.clear()
            self.error = ""
            self.mode = mode
            self.pid = int(pid) if (mode == "process" and pid is not None) else None
            self._thread = threading.Thread(
                target=self._run, args=(device_index, mode, self.pid), daemon=True)
            self._thread.start()
        return self.status()

    def stop(self) -> Dict[str, Any]:
        self._stop.set()
        t = self._thread
        if t:
            t.join(timeout=5)
        self.capturing = False
        self.level = 0.0
        return self.status()

    def _resolve_device(self, p, device_index):
        import pyaudiowpatch as pyaudio
        if device_index is not None:
            return p.get_device_info_by_index(int(device_index))
        wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
        dflt = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
        if dflt.get("isLoopbackDevice"):
            return dflt
        for lb in p.get_loopback_device_info_generator():
            if dflt["name"] in lb["name"]:
                return lb
        raise RuntimeError("No WASAPI loopback device found for the default output.")

    def _run(self, device_index, mode, pid):
        from websockets.sync.client import connect

        ws = source = pa = None
        q: "queue.Queue" = queue.Queue()
        try:
            ws = connect(self.produce_url, max_size=None, open_timeout=10)
            try:
                ws.recv(timeout=2)  # drain the config message
            except Exception:
                pass

            if mode == "process":
                if pid is None:
                    raise RuntimeError("process mode requires a pid")
                from proctap import ProcessAudioCapture
                in_rate, in_ch, in_dtype = 48000, 2, np.float32

                def cb_proc(pcm, frames):
                    if not self._stop.is_set():
                        q.put(pcm)

                source = ProcessAudioCapture(pid=int(pid), on_data=cb_proc)
                source.start()
                self.device_index, self.device_name = None, f"process pid={pid}"
            else:
                import pyaudiowpatch as pyaudio
                pa = pyaudio.PyAudio()
                dev = self._resolve_device(pa, device_index)
                in_rate, in_ch, in_dtype = int(dev["defaultSampleRate"]), int(dev["maxInputChannels"]), np.int16
                self.device_index, self.device_name = int(dev["index"]), dev["name"]

                def cb_sys(in_data, frame_count, time_info, status):
                    if not self._stop.is_set():
                        q.put(in_data)
                    return (None, pyaudio.paContinue)

                source = pa.open(format=pyaudio.paInt16, channels=in_ch, rate=in_rate, input=True,
                                 input_device_index=int(dev["index"]),
                                 frames_per_buffer=max(in_rate // 10, 512), stream_callback=cb_sys)
                source.start_stream()

            self.capturing = True
            logger.info("Capture started (mode=%s) on '%s'", mode, self.device_name)
            while not self._stop.is_set():
                try:
                    data = q.get(timeout=0.2)
                except queue.Empty:
                    self.level *= 0.5  # decay the meter during silence
                    continue
                pcm, arr = _to_pcm16k(data, in_rate, in_ch, in_dtype)
                if arr.size:
                    self.level = max(self.level * 0.5, float(np.max(np.abs(arr))))
                ws.send(pcm)
        except Exception as e:
            self.error = str(e)
            logger.warning("Capture thread error: %s", e)
        finally:
            self.capturing = False
            try:
                if mode == "process":
                    if source is not None:
                        source.stop()
                        source.close()
                elif source is not None:
                    source.stop_stream()
                    source.close()
            except Exception:
                pass
            try:
                if pa is not None:
                    pa.terminate()
            except Exception:
                pass
            try:
                if ws is not None:
                    ws.close()
            except Exception:
                pass
            logger.info("Capture stopped.")
