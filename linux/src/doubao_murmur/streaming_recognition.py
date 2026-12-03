"""A streaming model: text appears while the user speaks.

A bilingual (Chinese and English) streaming Zipformer decodes audio as it
arrives. When a pause ends a sentence, a punctuation model finishes it. On
the test clips its character error rate was about twice Qwen3-ASR's, but it
decoded 100 ms of audio in under 20 ms on one thread.
"""

from __future__ import annotations

import array
import logging
import re
import threading
import time
from dataclasses import dataclass

from doubao_murmur.config import AUDIO_SAMPLE_RATE
from doubao_murmur.local_recognition import ModelEngine, floats, models_dir
from doubao_murmur.text import join_text

logger = logging.getLogger(__name__)

MODEL_NAME = "sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"
PUNCTUATION_MODEL = "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8"
NUM_THREADS = 1  # about 25 times faster than real time

# The model emits the last words only once audio after them arrives.
_TAIL_PADDING = array.array("f", [0.0] * (AUDIO_SAMPLE_RATE * 66 // 100))
# The model writes English in capitals. Words are lower-cased except single
# letters ("I"); keeping short words as acronyms also kept THE, AND and YOU.
_SHOUTED_WORD = re.compile(r"(?<![A-Za-z])[A-Z]{2,}(?![A-Za-z])")


def _create_models():
    """Return the streaming recognizer and the punctuation model."""
    # sherpa-onnx raises (rather than exits) for missing or corrupt model files.
    import sherpa_onnx

    asr = models_dir() / MODEL_NAME
    recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(asr / "tokens.txt"),
        encoder=str(asr / "encoder-epoch-99-avg-1.int8.onnx"),
        decoder=str(asr / "decoder-epoch-99-avg-1.onnx"),
        joiner=str(asr / "joiner-epoch-99-avg-1.int8.onnx"),
        num_threads=NUM_THREADS,
        sample_rate=AUDIO_SAMPLE_RATE,
        feature_dim=80,
        decoding_method="greedy_search",
        enable_endpoint_detection=True,  # a 1.2 s pause after speech ends a sentence
    )
    punctuation = sherpa_onnx.OfflinePunctuation(sherpa_onnx.OfflinePunctuationConfig(
        model=sherpa_onnx.OfflinePunctuationModelConfig(
            ct_transformer=str(models_dir() / PUNCTUATION_MODEL / "model.int8.onnx"),
            num_threads=1,
        )
    ))
    return recognizer, punctuation


def _tidy(text: str) -> str:
    return _SHOUTED_WORD.sub(lambda word: word.group().lower(), text)


@dataclass
class _Progress:
    """One recording's stream; used only on the engine thread."""

    stream: object = None  # created from the recognizer once it is loaded
    text: str = ""         # punctuated sentences that have ended
    fed: int = 0           # bytes of audio given to the stream


class StreamingEngine(ModelEngine):
    """Decode audio as it arrives; punctuate each sentence when it ends."""

    PREVIEW_INTERVAL_MS = 100  # cheap, and the microphone delivers 100 ms blocks
    _recognizer = None
    _punctuation = None

    def new_progress(self) -> _Progress:
        return _Progress()

    def _load_models(self) -> None:
        self._recognizer, self._punctuation = _create_models()

    def _preview(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> str | None:
        if stop.is_set() or len(pcm) == progress.fed:
            return None
        self._accept(progress, floats(pcm[progress.fed:]))
        progress.fed = len(pcm)
        return join_text(progress.text, _tidy(self._recognizer.get_result(progress.stream)))

    def _finish(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> str:
        if stop.is_set():
            return ""
        started = time.monotonic()
        self._accept(progress, floats(pcm[progress.fed:]) + _TAIL_PADDING)
        progress.stream.input_finished()
        self._decode(progress)
        self._end_sentence(progress)
        logger.info(
            "Local ASR finished %.1f s of audio %.2f s after input ended",
            len(pcm) / (AUDIO_SAMPLE_RATE * 2), time.monotonic() - started,
        )
        return progress.text

    def _accept(self, progress: _Progress, audio: array.array) -> None:
        if progress.stream is None:
            progress.stream = self._recognizer.create_stream()
        progress.stream.accept_waveform(AUDIO_SAMPLE_RATE, audio)
        self._decode(progress)

    def _decode(self, progress: _Progress) -> None:
        while self._recognizer.is_ready(progress.stream):
            self._recognizer.decode_stream(progress.stream)
        if self._recognizer.is_endpoint(progress.stream):
            self._end_sentence(progress)

    def _end_sentence(self, progress: _Progress) -> None:
        sentence = _tidy(self._recognizer.get_result(progress.stream))
        if sentence:
            progress.text = join_text(progress.text, self._punctuation.add_punctuation(sentence))
        self._recognizer.reset(progress.stream)
