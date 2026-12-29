"""Qwen3-ASR through sherpa-onnx: accurate, previewed by recognizing again.

Qwen3-ASR only recognizes complete clips. While the user speaks, audio is
made final in chunks of at most CHUNK_SECONDS, and the unfinished rest is
recognized again for each preview. Chunks in which Silero VAD hears no
speech are skipped. The model ends every chunk like a sentence, so a
punctuation model decides whether a full stop at a cut stays.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass

from doubao_murmur.config import AUDIO_SAMPLE_RATE
from doubao_murmur.local_recognition import (
    ModelEngine, floats, load_punctuation, models_dir, samples,
)
from doubao_murmur.text import join_text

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

_FRAME_BYTES = AUDIO_SAMPLE_RATE // 10 * 2  # 100 ms of PCM16
_PAUSE_FRAMES = 3  # frames on each side of a cut, i.e. a 700 ms window
_CHUNK_BYTES = CHUNK_SECONDS * 10 * _FRAME_BYTES
_RECENT_BYTES = 15 * _FRAME_BYTES  # previews wait while the last 1.5 s has no speech
# After a pause in a real recording the decoder wrote "<|endoftext|>" and kept
# going with an invented sentence. Nothing after a special token is speech.
_SPECIAL_TOKEN = re.compile(r"<\|[^|]*\|>")

_JOIN_CONTEXT = 30  # characters on each side of a cut shown to the punctuation model
_HESITATION = re.compile(r"([，、]?)[嗯呃]+([，、。]?)")


def _create_models():
    """Return the recognizer, voice activity detector and punctuation model.

    The punctuation model is None when it is not downloaded.
    """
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
    vad = sherpa_onnx.VoiceActivityDetector(config)
    try:
        punctuation = load_punctuation()
    except RuntimeError as error:
        logger.warning("Full stops at chunk cuts are kept, no punctuation model: %s", error)
        punctuation = None
    return recognizer, vad, punctuation


def _is_han(char: str) -> bool:
    return "\u4e00" <= char <= "\u9fff"


def _join_chunks(left: str, right: str, punctuation) -> str:
    """Join chunk transcripts; a full stop that only marks the cut becomes a comma.

    Only a full stop between two Han characters is reconsidered. The model
    never rewrites the text itself: it would turn "1.7B" into "1 . 7B". Some
    mark always stays: where the model wanted none, dropping the full stop
    ran two dictated phone numbers together.
    """
    if (punctuation is None or not left.endswith("。") or not right
            or not _is_han(left[-2:-1]) or not _is_han(right[0])):
        return join_text(left, right)
    before = "".join(filter(str.isalnum, left[-_JOIN_CONTEXT:]))
    after = "".join(filter(str.isalnum, right[:_JOIN_CONTEXT]))
    mark = _char_after(punctuation.add_punctuation(before + after), len(before))
    return left[:-1] + ("。" if mark in ("。", "？", "！") else "，") + right


def _char_after(text: str, count: int) -> str:
    """Return the character that follows the first `count` letters of text."""
    for char in text:
        if count == 0:
            return char
        count -= char.isalnum()
    return ""


def _drop_hesitations(text: str) -> str:
    """Remove "嗯" and "呃", unless nothing else was said."""
    def replace(match):
        before, after = match.groups()
        if before:
            return after or before
        # "好了嗯。" still ends a sentence; "嗯。" on its own does not.
        previous = text[match.start() - 1:match.start()]
        return after if after == "。" and previous.isalnum() else ""

    cleaned = _HESITATION.sub(replace, text).strip()
    return cleaned if any(map(str.isalnum, cleaned)) else text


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


def _energy(pcm: bytes) -> int:
    return sum(sample * sample for sample in samples(pcm))


def _has_speech(vad, pcm: bytes) -> bool:
    """Report whether the VAD hears speech, stopping at the first it hears."""
    # Feed one window per call: sherpa-onnx merges a longer call into one decision.
    vad.reset()
    for start in range(0, len(pcm) // 2 - _VAD_WINDOW + 1, _VAD_WINDOW):
        vad.accept_waveform(floats(pcm[start * 2:(start + _VAD_WINDOW) * 2]))
        if vad.is_speech_detected():
            return True
    vad.flush()
    return not vad.empty()


@dataclass
class _Progress:
    """How far one recording is recognized; used only on the engine thread."""

    text: str = ""      # final text of the audio before `committed`
    committed: int = 0  # bytes of audio made final
    previewed: int = 0  # bytes of audio at the last preview


class QwenEngine(ModelEngine):
    """Make audio final in chunks and recognize the unfinished rest again."""

    PREVIEW_INTERVAL_MS = 250
    _recognizer = None
    _vad = None
    _punctuation = None

    def new_progress(self) -> _Progress:
        return _Progress()

    def _load_models(self) -> None:
        self._recognizer, self._vad, self._punctuation = _create_models()

    def _preview(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> str | None:
        recent = pcm[max(progress.committed, len(pcm) - _RECENT_BYTES):]
        if stop.is_set() or len(pcm) == progress.previewed or not _has_speech(self._vad, recent):
            return None
        progress.previewed = len(pcm)
        self._commit_chunks(progress, pcm, stop)
        return _drop_hesitations(
            self._join(progress.text, self._recognize(pcm[progress.committed:]))
        )

    def _finish(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> str:
        started = time.monotonic()
        pending = len(pcm) - progress.committed
        self._commit_chunks(progress, pcm, stop)
        if stop.is_set():
            return ""
        text = _drop_hesitations(
            self._join(progress.text, self._recognize(pcm[progress.committed:]))
        )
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
            progress.text = self._join(progress.text, self._recognize(pending[:cut]))
            progress.committed += cut

    def _join(self, left: str, right: str) -> str:
        return _join_chunks(left, right, self._punctuation)

    def _recognize(self, pcm: bytes) -> str:
        if not _has_speech(self._vad, pcm):
            return ""
        stream = self._recognizer.create_stream()
        stream.accept_waveform(AUDIO_SAMPLE_RATE, floats(pcm))
        self._recognizer.decode_stream(stream)
        return _SPECIAL_TOKEN.split(stream.result.text, maxsplit=1)[0].strip()
