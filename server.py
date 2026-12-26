"""Local Russian speech-to-text service for DSH voice input.

The DSH desktop window refuses browser media permission (its Electron main
process only grants clipboard and notifications), so the microphone is opened
here, in this process, and the plugin only asks for start/stop over loopback
HTTP.

Endpoints
    GET  /health              -> service and model state
    GET  /devices             -> input devices and the default one
    POST /record/start        -> body: optional {"device": index|name}
    POST /record/stop         -> query: ?language=ru ; returns {"text", ...}
    POST /record/cancel       -> drop the current recording
    POST /transcribe          -> WAV bytes in the body (debug / other tools)

Environment
    DSH_VOICE_MODEL      whisper model size or path (default: small)
    DSH_VOICE_LANGUAGE   default language (default: ru)
    DSH_VOICE_PORT       listener port (default: 8756)
    DSH_VOICE_THREADS    CPU threads for inference (default: 8)
    DSH_VOICE_MODELS     model cache directory
    DSH_VOICE_DEVICE     input device index or name substring (default: system default)
    DSH_VOICE_WINDOW_MARGIN  silence padding after speech in seconds (default: 8)
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np

ROOT = os.path.dirname(os.path.abspath(__file__))
MODEL_NAME = os.environ.get("DSH_VOICE_MODEL", "small")
DEFAULT_LANGUAGE = os.environ.get("DSH_VOICE_LANGUAGE", "ru")
PORT = int(os.environ.get("DSH_VOICE_PORT", "8756"))
THREADS = int(os.environ.get("DSH_VOICE_THREADS", "8"))
MODELS_DIR = os.environ.get("DSH_VOICE_MODELS", os.path.join(ROOT, "models"))
DEVICE_HINT = os.environ.get("DSH_VOICE_DEVICE", "").strip()
SAMPLE_RATE = 16000
MAX_BYTES = 32 * 1024 * 1024
MAX_RECORD_SECONDS = 120

# Whisper always pads a window to 30 s. For short dictation that costs the same
# as a full 30-second phrase, so pad to the speech length plus a margin instead:
# measured 1.2-1.4 s per phrase against 3.0 s, with identical transcripts on the
# phrase set. The margin is what keeps the decoder from looping on short clips.
WHISPER_FRAMES = 3000  # 30 s at 100 frames per second
PAD_MARGIN_FRAMES = int(float(os.environ.get("DSH_VOICE_WINDOW_MARGIN", "8")) * 100)

os.makedirs(MODELS_DIR, exist_ok=True)

_state = {"model": None, "error": None, "loaded_at": None, "language": DEFAULT_LANGUAGE}
_lock = threading.Lock()
_window = threading.local()


def log(message: str) -> None:
    sys.stderr.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
    sys.stderr.flush()


def raise_priority() -> None:
    """Ask Windows for high priority so other apps cannot stretch dictation latency."""
    if os.name != "nt":
        return
    try:
        import ctypes

        high_priority_class = 0x00000080
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.SetPriorityClass.restype = ctypes.c_int
        handle = ctypes.c_void_p(kernel32.GetCurrentProcess())
        if kernel32.SetPriorityClass(handle, high_priority_class):
            log("process priority raised to HIGH")
        else:
            log(f"process priority could not be raised (error {ctypes.get_last_error()})")
    except Exception as error:  # noqa: BLE001
        log(f"priority boost skipped: {error}")


# --------------------------------------------------------------------------
# Speech recognition
# --------------------------------------------------------------------------


def load_model() -> None:
    from faster_whisper import WhisperModel

    started = time.time()
    log(f"loading whisper model '{MODEL_NAME}' from {MODELS_DIR}")
    model = WhisperModel(
        MODEL_NAME,
        device="cpu",
        compute_type="int8",
        download_root=MODELS_DIR,
        cpu_threads=THREADS,
        num_workers=1,
    )
    _state["model"] = model
    _state["loaded_at"] = started
    log(f"model ready in {time.time() - started:.1f}s")


def warm_up() -> None:
    try:
        load_model()
        # Warm the exact code path used for dictation: feature extraction,
        # Silero VAD and the decoder, not just the raw encoder.
        noise = (np.random.default_rng(0).standard_normal(SAMPLE_RATE * 5) * 0.01).astype(np.float32)
        with _lock:
            _state["model"].transcribe(noise, language=DEFAULT_LANGUAGE, beam_size=1,
                                       without_timestamps=True, vad_filter=True)
        log("warm-up finished")
    except Exception as error:  # noqa: BLE001 - surfaced to /health
        _state["error"] = f"{type(error).__name__}: {error}"
        log(f"model load failed: {_state['error']}")


def decode_wav(raw: bytes) -> np.ndarray:
    """Return mono float32 samples at 16 kHz from an arbitrary WAV payload."""
    with wave.open(io.BytesIO(raw), "rb") as reader:
        channels = reader.getnchannels()
        width = reader.getsampwidth()
        rate = reader.getframerate()
        frames = reader.readframes(reader.getnframes())

    if width == 2:
        samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 1:
        samples = (np.frombuffer(frames, dtype="<u1").astype(np.float32) - 128.0) / 128.0
    elif width == 4:
        samples = np.frombuffer(frames, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"unsupported sample width: {width}")

    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    return resample(samples, rate)


def resample(samples: np.ndarray, rate: int) -> np.ndarray:
    """Linear resampling to 16 kHz, which is what whisper expects."""
    if rate == SAMPLE_RATE or len(samples) == 0:
        return samples.astype(np.float32)
    duration = len(samples) / rate
    target_len = max(1, int(round(duration * SAMPLE_RATE)))
    source_index = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
    target_index = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
    return np.interp(target_index, source_index, samples).astype(np.float32)


def _prepare_short_window() -> None:
    """Teach faster-whisper to pad to speech length + margin instead of 30 s.

    The library imports `pad_or_trim` into its own module namespace, so the
    replacement has to land there. A thread-local margin keeps the fallback
    (full 30-second window) thread-safe.
    """
    import faster_whisper.transcribe as faster_whisper_transcribe

    original = faster_whisper_transcribe.pad_or_trim

    def pad_or_trim(feature: np.ndarray, length: int | None = None) -> np.ndarray:
        if length is not None:
            return original(feature, length)
        frames = feature.shape[-1]
        margin = getattr(_window, "margin", PAD_MARGIN_FRAMES)
        target = min(WHISPER_FRAMES, frames + margin)
        if target <= frames:
            return feature
        return np.pad(feature, ((0, 0), (0, target - frames)), mode="constant")

    faster_whisper_transcribe.pad_or_trim = pad_or_trim


def _looks_degenerate(text: str) -> bool:
    """Catch the decoder looping on the same sentence a few times."""
    parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]
    if len(parts) < 4:
        return False
    counts: dict[str, int] = {}
    for part in parts:
        counts[part] = counts.get(part, 0) + 1
    return max(counts.values()) >= 3


def transcribe(samples: np.ndarray, language: str | None) -> str:
    model = _state["model"]
    if model is None:
        raise RuntimeError("model is not loaded yet")

    options = dict(
        task="transcribe",
        beam_size=1,
        best_of=1,
        temperature=0.0,
        condition_on_previous_text=False,
        without_timestamps=True,
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=300, speech_pad_ms=200),
    )
    if language and language != "auto":
        options["language"] = language

    def run(margin: int) -> str:
        _window.margin = margin
        try:
            with _lock:
                segments, _info = model.transcribe(samples, **options)
                parts = [segment.text.strip() for segment in segments]
        finally:
            _window.margin = PAD_MARGIN_FRAMES
        return " ".join(part for part in parts if part).strip()

    text = run(PAD_MARGIN_FRAMES)
    if _looks_degenerate(text):
        log("transcript looks repetitive; retrying with the full 30 s window")
        text = run(WHISPER_FRAMES)
    return text


# --------------------------------------------------------------------------
# Microphone capture
# --------------------------------------------------------------------------


class Recorder:
    """One microphone capture at a time, owned by this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stream = None
        self._chunks: list[np.ndarray] = []
        self._rate = 0
        self._started = 0.0
        self._device_name = ""
        self._overflowed = False

    @property
    def active(self) -> bool:
        return self._stream is not None

    def _on_audio(self, indata, frames, time_info, status) -> None:  # noqa: ANN001
        if status:
            log(f"capture status: {status}")
        chunk = indata.copy()
        with self._lock:
            if self._stream is None:
                return
            self._chunks.append(chunk)
            total = sum(len(part) for part in self._chunks) / self._rate
            if total >= MAX_RECORD_SECONDS:
                self._overflowed = True

    def start(self, device=None) -> dict:
        import sounddevice as sd

        with self._lock:
            if self._stream is not None:
                raise RuntimeError("Запись уже идёт")
            index = resolve_device(sd, device)
            info = sd.query_devices(index, "input")
            rate = int(info.get("default_samplerate") or 48000)
            stream = sd.InputStream(
                device=index,
                samplerate=rate,
                channels=1,
                dtype="float32",
                callback=self._on_audio,
            )
            self._chunks = []
            self._overflowed = False
            self._rate = rate
            self._started = time.time()
            self._device_name = str(info.get("name", index))
            stream.start()
            self._stream = stream
        log(f"recording from '{self._device_name}' at {rate} Hz")
        return {"device": self._device_name, "samplerate": rate}

    def stop(self) -> tuple[np.ndarray, float, float]:
        with self._lock:
            stream, chunks, rate, started = self._stream, self._chunks, self._rate, self._started
            self._stream = None
            self._chunks = []
        if stream is None:
            raise RuntimeError("Запись не идёт")
        try:
            stream.stop()
            stream.close()
        finally:
            pass
        if not chunks:
            return np.zeros(0, dtype=np.float32), 0.0, 0.0
        samples = np.concatenate(chunks, axis=0).reshape(-1).astype(np.float32)
        duration = len(samples) / rate if rate else 0.0
        rms = float(np.sqrt(np.mean(samples ** 2))) if len(samples) else 0.0
        log(f"captured {duration:.2f}s from '{self._device_name}' (rms={rms:.5f})")
        return resample(samples, rate), duration, rms

    def cancel(self) -> None:
        with self._lock:
            stream = self._stream
            self._stream = None
            self._chunks = []
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:  # noqa: BLE001 - already closed
                pass
            log("recording cancelled")

    def watchdog(self) -> None:
        while True:
            time.sleep(5)
            with self._lock:
                started = self._started
                stream = self._stream
                overflowed = self._overflowed
            if stream is not None and (overflowed or time.time() - started > MAX_RECORD_SECONDS + 15):
                log("recording exceeded its limit; stopping")
                try:
                    self.stop()
                except Exception:  # noqa: BLE001
                    pass


recorder = Recorder()


LOOPBACK_HINTS = ("streaming", "stereo mix", "what u hear", "loopback", "микшер", "переназначение")


def system_default_index(sd) -> int:  # noqa: ANN001
    """System default input index, or -1 when Windows reports none."""
    try:
        value = sd.default.device
        index = int(value[0]) if hasattr(value, "__getitem__") else int(value)
    except Exception:  # noqa: BLE001
        return -1
    if index < 0:
        return -1
    try:
        info = sd.query_devices(index, "input")
    except Exception:  # noqa: BLE001
        return -1
    return index if info.get("max_input_channels", 0) > 0 else -1


def preferred_input_index(sd) -> int:  # noqa: ANN001
    """Prefer a real microphone over loopback/stream devices for dictation."""
    default = system_default_index(sd)
    if default >= 0:
        name = str(sd.query_devices(default, "input").get("name", "")).lower()
        if not any(hint in name for hint in LOOPBACK_HINTS):
            return default
    inputs = [
        (index, str(info.get("name", "")).lower())
        for index, info in enumerate(sd.query_devices())
        if info.get("max_input_channels", 0) > 0
    ]
    for index, name in inputs:
        if not any(hint in name for hint in LOOPBACK_HINTS):
            return index
    if default >= 0:
        return default
    return inputs[0][0] if inputs else -1


def resolve_device(sd, device):  # noqa: ANN001
    """Pick an input device: explicit request, env hint, then a sensible default."""
    candidates = []
    for value in (device, DEVICE_HINT):
        if value is None or value == "":
            continue
        if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
            candidates.append(int(value))
            continue
        needle = str(value).strip().lower()
        for index, info in enumerate(sd.query_devices()):
            if info.get("max_input_channels", 0) > 0 and needle in str(info.get("name", "")).lower():
                candidates.append(index)
                break
    for index in candidates:
        try:
            info = sd.query_devices(index, "input")
        except Exception:  # noqa: BLE001
            continue
        if info.get("max_input_channels", 0) > 0:
            return index
    index = preferred_input_index(sd)
    if index < 0:
        raise RuntimeError("Не найден микрофон")
    return index


def list_devices() -> list[dict]:
    import sounddevice as sd

    preferred = preferred_input_index(sd)
    seen: dict[str, dict] = {}
    for index, info in enumerate(sd.query_devices()):
        if info.get("max_input_channels", 0) <= 0:
            continue
        name = str(info.get("name", ""))
        if name in seen:
            continue
        seen[name] = {
            "index": index,
            "name": name,
            "channels": int(info.get("max_input_channels", 0)),
            "default": index == preferred,
        }
    return list(seen.values())


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # keep the log file readable
        log(f"{self.address_string()} {fmt % args}")

    def handle_one_request(self) -> None:
        # A browser that closes a keep-alive socket is routine, not a crash.
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    def _cors(self) -> None:
        self.send_header("access-control-allow-origin", "*")
        self.send_header("access-control-allow-headers", "content-type")
        self.send_header("access-control-allow-methods", "GET, POST, OPTIONS")

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("content-length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    def do_OPTIONS(self) -> None:  # noqa: N802 - http.server API
        self.send_response(204)
        self._cors()
        self.send_header("content-length", "0")
        self.end_headers()

    def _body(self) -> bytes:
        length = int(self.headers.get("content-length") or 0)
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        url = urlparse(self.path)
        if url.path == "/health":
            self._send(200, {
                "ok": _state["model"] is not None,
                "model": MODEL_NAME,
                "loaded": _state["model"] is not None,
                "language": _state["language"],
                "recording": recorder.active,
                "error": _state["error"],
            })
            return
        if url.path == "/devices":
            try:
                self._send(200, {"devices": list_devices()})
            except Exception as error:  # noqa: BLE001
                self._send(503, {"error": f"{type(error).__name__}: {error}"})
            return
        self._send(404, {"error": "unknown endpoint"})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        url = urlparse(self.path)
        language = (parse_qs(url.query).get("language") or [DEFAULT_LANGUAGE])[0]

        if url.path == "/record/start":
            raw = self._body()
            device = None
            if raw:
                try:
                    device = json.loads(raw.decode("utf-8")).get("device")
                except Exception:  # noqa: BLE001
                    device = None
            try:
                info = recorder.start(device)
            except RuntimeError as error:
                self._send(409, {"error": str(error)})
            except Exception as error:  # noqa: BLE001
                log(f"record start failed: {type(error).__name__}: {error}")
                self._send(503, {"error": f"{type(error).__name__}: {error}"})
            else:
                self._send(200, {"ok": True, **info})
            return

        if url.path == "/record/cancel":
            recorder.cancel()
            self._send(200, {"ok": True})
            return

        if url.path == "/record/stop":
            if _state["model"] is None:
                self._send(503, {"error": _state["error"] or "model is not loaded yet"})
                return
            started = time.time()
            try:
                samples, duration, rms = recorder.stop()
            except RuntimeError as error:
                self._send(409, {"error": str(error)})
                return
            except Exception as error:  # noqa: BLE001
                log(f"record stop failed: {type(error).__name__}: {error}")
                self._send(500, {"error": f"{type(error).__name__}: {error}"})
                return
            if duration < 0.3:
                self._send(200, {"text": "", "duration": round(duration, 2), "seconds": 0.0, "rms": round(rms, 5)})
                return
            try:
                text = transcribe(samples, language)
            except Exception as error:  # noqa: BLE001
                log(f"transcription failed: {type(error).__name__}: {error}")
                self._send(500, {"error": f"{type(error).__name__}: {error}"})
                return
            elapsed = time.time() - started
            log(f"transcribed {duration:.2f}s audio in {elapsed:.2f}s -> {text!r}")
            self._send(200, {"text": text, "duration": round(duration, 2),
                             "seconds": round(elapsed, 2), "rms": round(rms, 5)})
            return

        if url.path == "/transcribe":
            raw = self._body()
            if not raw:
                self._send(413, {"error": "invalid audio size"})
                return
            if _state["model"] is None:
                self._send(503, {"error": _state["error"] or "model is not loaded yet"})
                return
            started = time.time()
            try:
                samples = decode_wav(raw)
            except Exception as error:  # noqa: BLE001
                self._send(400, {"error": f"invalid wav: {error}"})
                return
            duration = len(samples) / SAMPLE_RATE
            try:
                text = transcribe(samples, language)
            except Exception as error:  # noqa: BLE001
                log(f"transcription failed: {type(error).__name__}: {error}")
                self._send(500, {"error": f"{type(error).__name__}: {error}"})
                return
            elapsed = time.time() - started
            log(f"transcribed {duration:.2f}s audio in {elapsed:.2f}s -> {text!r}")
            self._send(200, {"text": text, "duration": round(duration, 2), "seconds": round(elapsed, 2)})
            return

        self._send(404, {"error": "unknown endpoint"})


def main() -> None:
    raise_priority()
    _prepare_short_window()
    threading.Thread(target=warm_up, name="warm-up", daemon=True).start()
    threading.Thread(target=recorder.watchdog, name="watchdog", daemon=True).start()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as error:
        # Another instance already owns the port; leave it alone instead of
        # lingering in the background with a loaded model.
        log(f"port {PORT} is busy ({error}); exiting")
        os._exit(0)
    log(f"listening on http://127.0.0.1:{PORT} (model={MODEL_NAME}, language={DEFAULT_LANGUAGE}, threads={THREADS})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
