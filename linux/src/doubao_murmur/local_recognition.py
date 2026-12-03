"""Offline recognition with Qwen3-ASR through sherpa-onnx.

Text is previewed while the user speaks: audio is made final in chunks of at
most CHUNK_SECONDS, and the unfinished rest is recognized again for each
preview. Chunks in which Silero VAD hears no speech are skipped. Nothing is
sent over the network, and no Doubao login is needed.
"""

from __future__ import annotations

import array
import logging
import os
import re
import threading
import time
import unicodedata
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from gi.repository import GLib

from doubao_murmur.config import AUDIO_SAMPLE_RATE, CONFIG_DIR_NAME
from doubao_murmur.recognition import RecognitionCallbacks
from doubao_murmur.session_status import ConnectionPhase, SessionFault, SessionStatus

logger = logging.getLogger(__name__)

MODEL_NAME = "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"
VAD_MODEL = "silero_vad.onnx"

# Previews run back to back while the user speaks. With 4 threads they kept
# 6.3 cores busy (onnxruntime threads spin between operators); 2 threads used
# 2.3 cores and refreshed almost as often (median 0.97 s vs 0.84 s).
NUM_THREADS = 2

# Chunks without speech are skipped: from a few seconds of room tone alone
# the decoder wrote whole sentences (3 of 21 such recordings). Mixed with room
# tone, Silero at 0.25 passed none of 72 noise-only clips and missed only
# clipped sub-second fragments; its default 0.5 missed more, 0.2 let room
# tone through.
VAD_THRESHOLD = 0.25
VAD_MIN_SPEECH_SECONDS = 0.1
_VAD_WINDOW = 512  # samples per Silero window at 16 kHz

# Decoding time and retained memory grow faster than the audio (one 60 s pass
# took 15 s and left ~4.5 GB resident), and each preview recognizes again all
# audio not yet final. So audio is made final in chunks of at most 6 s while
# recording: with 10 s chunks, previews of fast English speech fell up to 6 s
# behind and 4.7 s of work remained after input ended; 6 s chunks kept those
# near 3 s and 1.7 s with comparable transcripts. Chunks are cut in the quietest
# 700 ms of their last 3 s: a single quiet frame can sit at the edge of a word
# in noisy audio; a window cannot.
CHUNK_SECONDS = 6
SPLIT_SEARCH_SECONDS = 3
MAX_TOTAL_LEN = 512  # KV cache: prompt + 6 s of audio (~80 tokens) + text
MAX_NEW_TOKENS = 256
PREVIEW_INTERVAL_MS = 250  # from one preview finishing to the next starting

_FRAME_BYTES = AUDIO_SAMPLE_RATE // 10 * 2  # 100 ms of PCM16
_PAUSE_FRAMES = 3  # frames on each side of a cut, i.e. a 700 ms window
_CHUNK_BYTES = CHUNK_SECONDS * 10 * _FRAME_BYTES
_RECENT_BYTES = 15 * _FRAME_BYTES  # previews wait while the last 1.5 s has no speech
# After a pause in a real recording the decoder wrote "<|endoftext|>" and kept
# going with an invented sentence. Nothing after a special token is speech.
_SPECIAL_TOKEN = re.compile(r"<\|[^|]*\|>")


def models_dir() -> Path:
    data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(data_home) / CONFIG_DIR_NAME / "models"


def _create_models():
    """Return the recognizer and voice activity detector."""
    # sherpa-onnx raises (rather than exits) for missing or corrupt model files.
    import sherpa_onnx

    asr = models_dir() / MODEL_NAME
    recognizer = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
        conv_frontend=str(asr / "conv_frontend.onnx"),
        encoder=str(asr / "encoder.int8.onnx"),
        decoder=str(asr / "decoder.int8.onnx"),
        tokenizer=str(asr / "tokenizer"),
        num_threads=NUM_THREADS,
        max_total_len=MAX_TOTAL_LEN,
        max_new_tokens=MAX_NEW_TOKENS,
    )
    config = sherpa_onnx.VadModelConfig()
    config.silero_vad.model = str(models_dir() / VAD_MODEL)
    config.silero_vad.threshold = VAD_THRESHOLD
    config.silero_vad.min_speech_duration = VAD_MIN_SPEECH_SECONDS
    config.silero_vad.window_size = _VAD_WINDOW
    config.sample_rate = AUDIO_SAMPLE_RATE
    return recognizer, sherpa_onnx.VoiceActivityDetector(config)


def _find_cut(pcm: bytes) -> int:
    """Return where to end a chunk of 16 kHz PCM16 longer than CHUNK_SECONDS."""
    limit = CHUNK_SECONDS * 10  # frames
    first = limit - SPLIT_SEARCH_SECONDS * 10
    energy = {
        frame: _energy(pcm[frame * _FRAME_BYTES:(frame + 1) * _FRAME_BYTES])
        for frame in range(first - _PAUSE_FRAMES, limit)
    }

    def pause_energy(center):
        return sum(energy[f] for f in range(center - _PAUSE_FRAMES, center + _PAUSE_FRAMES + 1))

    center = min(range(first, limit - _PAUSE_FRAMES), key=pause_energy)
    return center * _FRAME_BYTES + _FRAME_BYTES // 2


def _samples(pcm: bytes) -> array.array:
    samples = array.array("h")
    samples.frombytes(pcm)
    return samples


def _floats(pcm: bytes) -> array.array:
    return array.array("f", [s / 32768 for s in _samples(pcm)])


def _energy(pcm: bytes) -> int:
    return sum(sample * sample for sample in _samples(pcm))


def _has_speech(vad, pcm: bytes) -> bool:
    """Report whether the VAD hears speech, stopping at the first it hears."""
    # Feed one window per call: sherpa-onnx merges a longer call into one decision.
    vad.reset()
    for start in range(0, len(pcm) // 2 - _VAD_WINDOW + 1, _VAD_WINDOW):
        vad.accept_waveform(_floats(pcm[start * 2:(start + _VAD_WINDOW) * 2]))
        if vad.is_speech_detected():
            return True
    vad.flush()
    return not vad.empty()


def _join(left: str, right: str) -> str:
    """Join chunk transcripts with a space unless a CJK character meets it."""
    if not left or not right:
        return left or right
    wide = ("W", "F")
    if (unicodedata.east_asian_width(left[-1]) in wide
            or unicodedata.east_asian_width(right[0]) in wide):
        return left + right
    return f"{left} {right}"


@dataclass
class _Progress:
    """How far one recording is recognized; used only on the engine thread."""

    text: str = ""      # final text of the audio before `committed`
    committed: int = 0  # bytes of audio made final
    previewed: int = 0  # bytes of audio at the last preview


class LocalEngine:
    """Own the models and the only thread that loads or runs them.

    Methods are called on GTK. Loading is the first job on the engine thread,
    so recognition queued after it never needs a separate readiness check.
    """

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-asr")
        self._loading: Future | None = None
        self._recognizer = None
        self._vad = None

    def load(self) -> Future:
        """Start loading once; a failed load is retried by the next caller."""
        if self._loading is None or (
            self._loading.done() and self._loading.exception() is not None
        ):
            self._loading = self._executor.submit(self._load)
        return self._loading

    def _load(self) -> None:
        started = time.monotonic()
        self._recognizer, self._vad = _create_models()
        logger.info("Local ASR model loaded in %.1f s", time.monotonic() - started)

    def preview(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> Future:
        """Queue a preview of 16 kHz mono PCM16: the text so far, or None if unchanged."""
        return self._executor.submit(self._preview, progress, pcm, stop)

    def finish(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> Future:
        """Queue the final text; setting stop skips chunks not yet started."""
        return self._executor.submit(self._finish, progress, pcm, stop)

    def _preview(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> str | None:
        recent = pcm[max(progress.committed, len(pcm) - _RECENT_BYTES):]
        if stop.is_set() or len(pcm) == progress.previewed or not _has_speech(self._vad, recent):
            return None
        progress.previewed = len(pcm)
        self._commit_chunks(progress, pcm, stop)
        return _join(progress.text, self._recognize(pcm[progress.committed:]))

    def _finish(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> str:
        started = time.monotonic()
        pending = len(pcm) - progress.committed
        self._commit_chunks(progress, pcm, stop)
        if stop.is_set():
            return ""
        text = _join(progress.text, self._recognize(pcm[progress.committed:]))
        logger.info(
            "Local ASR finished %.1f s of audio: %.1f s left after input ended took %.1f s",
            len(pcm) / (AUDIO_SAMPLE_RATE * 2), pending / (AUDIO_SAMPLE_RATE * 2),
            time.monotonic() - started,
        )
        return text

    def _commit_chunks(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> None:
        """Make audio final chunk by chunk while more than CHUNK_SECONDS is pending."""
        while len(pcm) - progress.committed > _CHUNK_BYTES and not stop.is_set():
            pending = pcm[progress.committed:]
            cut = _find_cut(pending)
            progress.text = _join(progress.text, self._recognize(pending[:cut]))
            progress.committed += cut

    def _recognize(self, pcm: bytes) -> str:
        if not _has_speech(self._vad, pcm):
            return ""
        stream = self._recognizer.create_stream()
        stream.accept_waveform(AUDIO_SAMPLE_RATE, _floats(pcm))
        self._recognizer.decode_stream(stream)
        return _SPECIAL_TOKEN.split(stream.result.text, maxsplit=1)[0].strip()

    def close(self) -> None:
        """Cancel queued work; a running chunk finishes on the engine thread."""
        self._executor.shutdown(wait=False, cancel_futures=True)


class LocalRecognitionSession:
    """Recognize one recording, previewing its text while it is recorded."""

    def __init__(self, callbacks: RecognitionCallbacks, engine: LocalEngine) -> None:
        self._callbacks = callbacks
        self._engine = engine
        self._audio = bytearray()
        self._audio_lock = threading.Lock()
        self._progress = _Progress()
        self._stop = threading.Event()
        self._preview_timer: int | None = None
        self._recognition: Future | None = None
        self._input_ended = False
        self._closed = False

    def _on_main(self, callback):
        # Futures call back on the engine thread, or at once if already done.
        def dispatch(future):
            if not self._closed:
                callback(future)
            return GLib.SOURCE_REMOVE

        return lambda future: GLib.idle_add(dispatch, future)

    def start(self) -> None:
        # Speech is buffered while the model loads, so recording starts at once.
        self._engine.load().add_done_callback(self._on_main(self._on_loaded))
        self._callbacks.ready()
        self._schedule_preview()

    def send_audio(self, pcm: bytes) -> None:
        with self._audio_lock:
            self._audio += pcm

    def _recorded(self) -> bytes:
        with self._audio_lock:
            return bytes(self._audio)

    def _schedule_preview(self) -> None:
        # Previews are chained, so a slow one delays the next instead of queuing more.
        self._preview_timer = GLib.timeout_add(PREVIEW_INTERVAL_MS, self._request_preview)

    def _request_preview(self) -> bool:
        self._preview_timer = None
        self._engine.preview(self._progress, self._recorded(), self._stop).add_done_callback(
            self._on_main(self._on_preview)
        )
        return GLib.SOURCE_REMOVE

    def _on_preview(self, preview: Future) -> None:
        if self._input_ended:
            return  # The final text replaces any preview.
        try:
            text = preview.result()
        except Exception:
            logger.exception("Local ASR preview failed")
            self._callbacks.failed(SessionFault.RECOGNITION)
            return
        if text is not None:
            self._callbacks.result(text)
        self._schedule_preview()

    def finish(self) -> None:
        self._input_ended = True
        self._cancel_preview()
        self._callbacks.progress(
            SessionStatus(phase=ConnectionPhase.RECOGNIZING, phase_since=time.monotonic())
        )
        self._recognition = self._engine.finish(self._progress, self._recorded(), self._stop)
        self._recognition.add_done_callback(self._on_main(self._on_recognized))

    def _cancel_preview(self) -> None:
        if self._preview_timer is not None:
            GLib.source_remove(self._preview_timer)
            self._preview_timer = None

    def _on_loaded(self, loading: Future) -> None:
        # A failed load is reported here before any recognition queued after it.
        error = "engine closed" if loading.cancelled() else loading.exception()
        if error is not None:
            logger.error("Local ASR unavailable (models: %s): %r", models_dir(), error)
            self._callbacks.failed(SessionFault.LOCAL_UNAVAILABLE)

    def _on_recognized(self, recognition: Future) -> None:
        try:
            text = recognition.result()
        except Exception:
            logger.exception("Local ASR failed")
            self._callbacks.failed(SessionFault.RECOGNITION)
            return
        self._callbacks.result(text)
        self._callbacks.completed()

    def close(self) -> None:
        self._closed = True
        self._stop.set()
        self._cancel_preview()
        if self._recognition is not None:
            self._recognition.cancel()


class QwenModel:
    """Create the engine on first use; release it to free ~1.9 GB."""

    def __init__(self) -> None:
        self._engine: LocalEngine | None = None

    def create_session(self, callbacks: RecognitionCallbacks) -> LocalRecognitionSession:
        if self._engine is None:
            self._engine = LocalEngine()
        return LocalRecognitionSession(callbacks, self._engine)

    def release(self) -> None:
        """Close the engine; a recording still using it may fail."""
        if self._engine is not None:
            self._engine.close()
            self._engine = None
