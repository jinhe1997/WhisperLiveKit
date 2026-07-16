"""Server-side system-audio capture for the host console (ui-ux-spec §3.1).

Lets the host start/stop capture from the web console instead of running a
separate loopback client. The manager captures the selected output device's
WASAPI loopback (``system`` mode) on a background thread using PyAudioWPatch in
**callback mode** (so silence never blocks and stop is immediate), resamples to
16 kHz mono PCM, and streams it to the server's own ``/produce`` WebSocket --
which already runs ASR -> translate-all -> broadcast. Reusing ``/produce`` keeps
the audio path identical to the external loopback client.

The ``process`` audio-source mode (Zoom-only, see audio-source-selection-spec.md)
is a future addition; this is the ``system`` mode.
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


def _resample_mono16k(data: bytes, in_rate: int, channels: int) -> Tuple[bytes, np.ndarray]:
    """int16 interleaved capture bytes -> (16k mono s16le bytes, mono float array)."""
    global _librosa
    arr = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    if channels > 1:
        arr = arr.reshape(-1, channels).mean(axis=1)
    arr /= 32768.0
    if in_rate != TARGET_RATE:
        if _librosa is None:
            import librosa
            _librosa = librosa
        arr = _librosa.resample(arr, orig_sr=in_rate, target_sr=TARGET_RATE)
    pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    return pcm, arr


def list_loopback_devices() -> List[Dict[str, Any]]:
    """List WASAPI loopback devices (system-audio sources)."""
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


class CaptureManager:
    """Start/stop system-audio capture that feeds the server's own /produce."""

    def __init__(self, produce_url: str):
        self.produce_url = produce_url
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.capturing = False
        self.device_index: Optional[int] = None
        self.device_name = ""
        self.level = 0.0     # recent peak amplitude 0..1 (audio meter)
        self.error = ""

    def status(self) -> Dict[str, Any]:
        return {
            "capturing": self.capturing,
            "device_index": self.device_index,
            "device_name": self.device_name,
            "level": round(self.level, 4),
            "error": self.error,
        }

    def start(self, device_index: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            if self.capturing or (self._thread and self._thread.is_alive()):
                return self.status()
            self._stop.clear()
            self.error = ""
            self._thread = threading.Thread(target=self._run, args=(device_index,), daemon=True)
            self._thread.start()
        return self.status()

    def stop(self) -> Dict[str, Any]:
        self._stop.set()
        t = self._thread
        if t:
            t.join(timeout=4)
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

    def _run(self, device_index):
        import pyaudiowpatch as pyaudio
        from websockets.sync.client import connect

        ws = p = stream = None
        try:
            p = pyaudio.PyAudio()
            dev = self._resolve_device(p, device_index)
            rate, ch = int(dev["defaultSampleRate"]), int(dev["maxInputChannels"])
            self.device_index, self.device_name = int(dev["index"]), dev["name"]
            ws = connect(self.produce_url, max_size=None, open_timeout=10)
            try:
                ws.recv(timeout=2)  # drain the config message
            except Exception:
                pass
            q: "queue.Queue" = queue.Queue()

            def cb(in_data, frame_count, time_info, status):
                if not self._stop.is_set():
                    q.put(in_data)
                return (None, pyaudio.paContinue)

            stream = p.open(format=pyaudio.paInt16, channels=ch, rate=rate, input=True,
                            input_device_index=int(dev["index"]),
                            frames_per_buffer=max(rate // 10, 512), stream_callback=cb)
            stream.start_stream()
            self.capturing = True
            logger.info("Capture started on '%s' (%d Hz, %d ch)", self.device_name, rate, ch)
            while not self._stop.is_set():
                try:
                    data = q.get(timeout=0.2)
                except queue.Empty:
                    self.level *= 0.5  # decay the meter during silence
                    continue
                pcm, arr = _resample_mono16k(data, rate, ch)
                if arr.size:
                    self.level = max(self.level * 0.5, float(np.max(np.abs(arr))))
                ws.send(pcm)
        except Exception as e:
            self.error = str(e)
            logger.warning("Capture thread error: %s", e)
        finally:
            self.capturing = False
            for closer in (
                lambda: stream and (stream.stop_stream(), stream.close()),
                lambda: p and p.terminate(),
                lambda: ws and ws.close(),
            ):
                try:
                    closer()
                except Exception:
                    pass
            logger.info("Capture stopped.")
