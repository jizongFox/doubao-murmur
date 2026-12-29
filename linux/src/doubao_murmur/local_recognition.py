"""Recognition models that run on this computer: the shared engine and session.

A ModelEngine subclass owns its models and the one thread that loads and runs
them. LocalRecognitionSession takes any engine through a recording, and
LocalModel creates an engine on first use and frees it on release. Nothing is
sent over the network, and no Doubao login is needed.
"""

from __future__ import annotations

import array
import logging
import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from gi.repository import GLib

from doubao_murmur.config import CONFIG_DIR_NAME
from doubao_murmur.recognition import RecognitionCallbacks
from doubao_murmur.session_status import ConnectionPhase, SessionFault, SessionStatus

logger = logging.getLogger(__name__)

PUNCTUATION_MODEL = "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8"


def models_dir() -> Path:
    data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(data_home) / CONFIG_DIR_NAME / "models"


def load_punctuation():
    """Return the punctuation model; raise RuntimeError when its file is missing."""
    import sherpa_onnx

    return sherpa_onnx.OfflinePunctuation(sherpa_onnx.OfflinePunctuationConfig(
        model=sherpa_onnx.OfflinePunctuationModelConfig(
            ct_transformer=str(models_dir() / PUNCTUATION_MODEL / "model.int8.onnx"),
            num_threads=1,
        )
    ))


def samples(pcm: bytes) -> array.array:
    """PCM16 bytes as integer samples."""
    values = array.array("h")
    values.frombytes(pcm)
    return values


def floats(pcm: bytes) -> array.array:
    """PCM16 bytes as the float samples sherpa-onnx expects."""
    return array.array("f", [s / 32768 for s in samples(pcm)])


class EngineFault(Exception):
    """Recognition cannot run for a reason the user can fix, shown as this fault."""

    def __init__(self, fault: SessionFault) -> None:
        super().__init__(fault.value)
        self.fault = fault


class ModelEngine:
    """Load models once and run recordings' work in order on one thread.

    Methods are called on GTK. Loading is the first job on the thread, so
    recognition queued after it never needs a separate readiness check.
    Subclasses load their models and define how a recording is previewed and
    finished; those run on the engine thread with the recording's progress,
    which nothing else touches, and raise EngineFault for problems the user
    can fix.
    """

    PREVIEW_INTERVAL_MS = 250  # from one preview finishing to the next starting

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=type(self).__name__)
        self._loading: Future | None = None

    def load(self) -> Future:
        """Start loading once; a failed load is retried by the next caller."""
        if self._loading is None or (
            self._loading.done() and self._loading.exception() is not None
        ):
            self._loading = self._executor.submit(self._load)
        return self._loading

    def _load(self) -> None:
        started = time.monotonic()
        self._load_models()
        logger.info("Local ASR %s loaded in %.1f s", type(self).__name__, time.monotonic() - started)

    def preview(self, progress, pcm: bytes, stop: threading.Event) -> Future:
        """Queue a preview of 16 kHz mono PCM16: the text so far, or None if unchanged."""
        return self._executor.submit(self._preview, progress, pcm, stop)

    def finish(self, progress, pcm: bytes, stop: threading.Event) -> Future:
        """Queue the final text; setting stop abandons work not yet started."""
        return self._executor.submit(self._finish, progress, pcm, stop)

    def close(self) -> None:
        """Cancel queued work; a running job finishes on the engine thread."""
        self._executor.shutdown(wait=False, cancel_futures=True)

    def new_progress(self):
        """Return the state of one recording, used only on the engine thread."""
        raise NotImplementedError

    def _load_models(self) -> None:
        raise NotImplementedError

    def _preview(self, progress, pcm: bytes, stop: threading.Event) -> str | None:
        raise NotImplementedError

    def _finish(self, progress, pcm: bytes, stop: threading.Event) -> str:
        raise NotImplementedError


class LocalRecognitionSession:
    """Recognize one recording, previewing its text while it is recorded."""

    def __init__(self, callbacks: RecognitionCallbacks, engine: ModelEngine) -> None:
        self._callbacks = callbacks
        self._engine = engine
        self._audio = bytearray()
        self._audio_lock = threading.Lock()
        self._progress = engine.new_progress()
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
        self._preview_timer = GLib.timeout_add(
            self._engine.PREVIEW_INTERVAL_MS, self._request_preview
        )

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
        except Exception as error:
            self._fail("Local ASR preview failed", error)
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
        except Exception as error:
            self._fail("Local ASR failed", error)
            return
        self._callbacks.result(text)
        self._callbacks.completed()

    def _fail(self, message: str, error: BaseException) -> None:
        if isinstance(error, EngineFault):
            logger.error("%s: %s (%r)", message, error.fault.value, error.__cause__)
            self._callbacks.failed(error.fault)
        else:
            logger.error(message, exc_info=error)
            self._callbacks.failed(SessionFault.RECOGNITION)

    def close(self) -> None:
        self._closed = True
        self._stop.set()
        self._cancel_preview()
        if self._recognition is not None:
            self._recognition.cancel()


class LocalModel:
    """Create an engine on first use; release closes it to free its models."""

    def __init__(self, engine_type: type[ModelEngine]) -> None:
        self._engine_type = engine_type
        self._engine: ModelEngine | None = None

    def create_session(self, callbacks: RecognitionCallbacks) -> LocalRecognitionSession:
        if self._engine is None:
            self._engine = self._engine_type()
        return LocalRecognitionSession(callbacks, self._engine)

    def release(self) -> None:
        """Close the engine; a recording still using it may fail."""
        if self._engine is not None:
            self._engine.close()
            self._engine = None
