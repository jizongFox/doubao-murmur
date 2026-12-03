"""Offline recognition with Qwen3-ASR through sherpa-onnx.

A recording stays in memory and is recognized after input ends; segments in
which Silero VAD hears no speech are skipped. Nothing is sent over the
network, and no Doubao login is needed.
"""

from __future__ import annotations

import array
import logging
import os
import threading
import time
import unicodedata
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from gi.repository import GLib

from doubao_murmur.config import AUDIO_SAMPLE_RATE, CONFIG_DIR_NAME
from doubao_murmur.recognition import RecognitionCallbacks
from doubao_murmur.session_status import ConnectionPhase, SessionFault, SessionStatus

logger = logging.getLogger(__name__)

MODEL_NAME = "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"
VAD_MODEL = "silero_vad.onnx"
NUM_THREADS = 4  # On a 24-thread CPU, 8 threads were barely faster and 12 slower.

# Segments without speech are skipped: from a few seconds of room tone alone
# the decoder wrote whole sentences (3 of 21 such recordings). Mixed with room
# tone, Silero at 0.25 passed none of 72 noise-only clips and missed only
# clipped sub-second fragments; its default 0.5 missed more, 0.2 let room
# tone through.
VAD_THRESHOLD = 0.25
VAD_MIN_SPEECH_SECONDS = 0.1
_VAD_WINDOW = 512  # samples per Silero window at 16 kHz

# Decoding time and retained memory grow faster than the audio: on a Core
# Ultra 9 one 60 s pass took 15 s and left ~4.5 GB resident, a 20 s pass 2.5 s
# and ~2.4 GB. The KV cache also needs ~13 tokens per second of audio, so
# longer recordings are cut in the quietest 700 ms near each limit. A single
# quiet frame can sit at the edge of a word in noisy audio; a window cannot.
MAX_SEGMENT_SECONDS = 20
SPLIT_SEARCH_SECONDS = 5
MAX_TOTAL_LEN = 1024  # prompt + 20 s of audio (~260 tokens) + transcript
MAX_NEW_TOKENS = 512

_FRAME_BYTES = AUDIO_SAMPLE_RATE // 10 * 2  # 100 ms of PCM16
_PAUSE_FRAMES = 3  # frames on each side of a cut, i.e. a 700 ms window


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


def split_segments(pcm: bytes) -> list[bytes]:
    """Cut 16 kHz PCM16 into segments of at most MAX_SEGMENT_SECONDS."""
    limit = MAX_SEGMENT_SECONDS * 10  # frames
    first = limit - SPLIT_SEARCH_SECONDS * 10
    segments = []
    while len(pcm) > limit * _FRAME_BYTES:
        energy = {
            frame: _energy(pcm[frame * _FRAME_BYTES:(frame + 1) * _FRAME_BYTES])
            for frame in range(first - _PAUSE_FRAMES, limit)
        }

        def pause_energy(center):
            return sum(energy[f] for f in range(center - _PAUSE_FRAMES, center + _PAUSE_FRAMES + 1))

        center = min(range(first, limit - _PAUSE_FRAMES), key=pause_energy)
        cut = center * _FRAME_BYTES + _FRAME_BYTES // 2
        segments.append(pcm[:cut])
        pcm = pcm[cut:]
    segments.append(pcm)
    return segments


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
    """Join segment transcripts with a space unless a CJK character meets it."""
    if not left or not right:
        return left or right
    wide = ("W", "F")
    if (unicodedata.east_asian_width(left[-1]) in wide
            or unicodedata.east_asian_width(right[0]) in wide):
        return left + right
    return f"{left} {right}"


class LocalEngine:
    """Own the recognizer and the only thread that loads or runs it.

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

    def transcribe(self, pcm: bytes, stop: threading.Event) -> Future:
        """Queue 16 kHz mono PCM16; setting stop skips segments not yet started."""
        return self._executor.submit(self._transcribe, pcm, stop)

    def _transcribe(self, pcm: bytes, stop: threading.Event) -> str:
        started = time.monotonic()
        segments = split_segments(pcm)
        text = ""
        silent = 0
        for segment in segments:
            if stop.is_set():
                return ""
            if not _has_speech(self._vad, segment):
                silent += 1
                continue
            stream = self._recognizer.create_stream()
            stream.accept_waveform(AUDIO_SAMPLE_RATE, _floats(segment))
            self._recognizer.decode_stream(stream)
            text = _join(text, stream.result.text.strip())
        logger.info(
            "Local ASR processed %.1f s of audio in %d segment(s), %d without speech, in %.1f s",
            len(pcm) / (AUDIO_SAMPLE_RATE * 2), len(segments), silent,
            time.monotonic() - started,
        )
        return text

    def close(self) -> None:
        """Cancel queued work; a running segment finishes on the engine thread."""
        self._executor.shutdown(wait=False, cancel_futures=True)


class LocalRecognitionSession:
    """Keep one recording in memory and recognize it once input ends."""

    def __init__(self, callbacks: RecognitionCallbacks, engine: LocalEngine) -> None:
        self._callbacks = callbacks
        self._engine = engine
        self._audio = bytearray()
        self._audio_lock = threading.Lock()
        self._stop = threading.Event()
        self._recognition: Future | None = None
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

    def send_audio(self, pcm: bytes) -> None:
        with self._audio_lock:
            self._audio += pcm

    def finish(self) -> None:
        with self._audio_lock:
            pcm = bytes(self._audio)
        self._callbacks.progress(
            SessionStatus(phase=ConnectionPhase.RECOGNIZING, phase_since=time.monotonic())
        )
        self._recognition = self._engine.transcribe(pcm, self._stop)
        self._recognition.add_done_callback(self._on_main(self._on_recognized))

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
        if self._recognition is not None:
            self._recognition.cancel()
