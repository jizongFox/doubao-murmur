"""Qwen3-ASR on an NVIDIA GPU: the server behind the app's "gpu" backend.

vLLM needs Python 3.12, PyTorch and CUDA, which the app's Python does not
have, so this module runs in its own environment (see linux/README.md) and
keeps the model in GPU memory. Apart from qwen-asr and numpy it imports only
the standard library and app modules that do not need GTK.

One connection on the Unix socket per recording:

- the app writes 16 kHz mono PCM16 as it is recorded and shuts down its
  sending side when the recording ends;
- the server writes JSON lines {"text": ..., "final": false} whenever the
  text changes, then {"text": ..., "final": true}, or {"error": ...}, and
  closes.

Text appears through Qwen3-ASR's streaming decoder: every CHUNK_SECONDS it
recognizes the segment's audio again, continuing the text it wrote before.
That text is less accurate than recognizing the whole clip (on a noisy test
clip 43% of its characters differed from the reference, against none), so
the final text of a segment comes from recognizing it whole: when the
recording ends, and when the segment grows past SEGMENT_SECONDS and is cut
in a pause. Segments also bound the work per update and the GPU memory.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from doubao_murmur.config import AUDIO_SAMPLE_RATE, gpu_server_socket
from doubao_murmur.text import join_text

logger = logging.getLogger("doubao_murmur.gpu_server")

DEFAULT_MODEL = "Qwen/Qwen3-ASR-1.7B"
# The KV cache needs little: one recording at a time, a segment of audio
# (~13 tokens per second) and its text. Sizing it directly keeps vLLM from
# reserving a share of the whole GPU.
KV_CACHE_BYTES = 512 << 20
# With the KV cache sized, this fraction is only vLLM's check of free GPU
# memory at startup. Its default, 0.9, refused to start on a 16 GB GPU on
# which another program held 4 GB, although the server uses 5-7 GB.
FREE_GPU_MEMORY_NEEDED = 0.3
MAX_MODEL_LEN = 2048
MAX_BATCHED_TOKENS = 1024  # also the encoder budget: ~75 s of audio per request

# The official streaming demo's settings, with chunks of 0.5 s instead of 1 s
# for quicker text (decoding one took ~0.1 s on an RTX 5080 Laptop): the
# first 4 s are recognized afresh each time; after that only the last 5
# tokens may still change.
CHUNK_SECONDS = 0.5
UNFIXED_CHUNKS = 8
UNFIXED_TOKENS = 5
STREAM_NEW_TOKENS = 32
WHOLE_NEW_TOKENS = 256

# Cuts cost accuracy: against the test clips' transcripts, final text from
# 15 s segments differed in 12% of characters on average, 20 s in 9%, 30 s
# in 3%. Recognizing a segment whole took 0.33 s for 5 s of audio and 1.05 s
# for 30 s, which bounds the wait after the recording ends.
SEGMENT_SECONDS = 30
SPLIT_SEARCH_SECONDS = 5
_FRAME = AUDIO_SAMPLE_RATE // 10  # 100 ms
_PAUSE_FRAMES = 3  # frames on each side of a cut, i.e. a 700 ms window

IDLE_TIMEOUT_SECONDS = 10  # the app sends audio every ~0.1 s while recording


def find_cut(audio: np.ndarray) -> int:
    """Return where to end a segment: in the quietest 700 ms of its last 5 s."""
    frames = len(audio) // _FRAME
    energy = np.square(audio[:frames * _FRAME].reshape(frames, _FRAME)).sum(axis=1)
    # windows[i] is the energy of the 700 ms centred on frame i + _PAUSE_FRAMES.
    windows = np.convolve(energy, np.ones(2 * _PAUSE_FRAMES + 1), mode="valid")
    first = frames - SPLIT_SEARCH_SECONDS * 10
    centre = first + int(np.argmin(windows[first - _PAUSE_FRAMES:frames - 2 * _PAUSE_FRAMES]))
    return centre * _FRAME + _FRAME // 2


class Recognizer:
    """Qwen3-ASR in vLLM; use it from one thread only."""

    def __init__(self, model: str) -> None:
        from qwen_asr import Qwen3ASRModel
        from vllm import SamplingParams

        self._streaming = Qwen3ASRModel.LLM(
            model=model,
            kv_cache_memory_bytes=KV_CACHE_BYTES,
            gpu_memory_utilization=FREE_GPU_MEMORY_NEEDED,
            max_new_tokens=STREAM_NEW_TOKENS,
            max_model_len=MAX_MODEL_LEN,
            max_num_batched_tokens=MAX_BATCHED_TOKENS,
            max_num_seqs=2,
        )
        # The same engine, decoding whole clips with room for their text.
        self._whole = Qwen3ASRModel(
            "vllm", self._streaming.model, self._streaming.processor,
            SamplingParams(temperature=0.0, max_tokens=WHOLE_NEW_TOKENS),
        )

    def new_stream(self):
        return self._streaming.init_streaming_state(
            unfixed_chunk_num=UNFIXED_CHUNKS,
            unfixed_token_num=UNFIXED_TOKENS,
            chunk_size_sec=CHUNK_SECONDS,
        )

    def stream(self, audio: np.ndarray, state) -> str:
        """Add audio to a stream; return its text so far."""
        self._streaming.streaming_transcribe(audio, state)
        return state.text

    def recognize(self, audio: np.ndarray) -> str:
        if len(audio) < _FRAME:
            return ""  # too short for a word
        return self._whole.transcribe(audio=(audio, AUDIO_SAMPLE_RATE))[0].text


class Recording:
    """One recording's audio and text; use it from the recognizer's thread."""

    def __init__(self, recognizer: Recognizer) -> None:
        self._recognizer = recognizer
        self._text = ""  # final text of the segments before this one
        self._segment = np.zeros(0, np.float32)
        self._stream = recognizer.new_stream()
        self.seconds = 0.0

    def add(self, pcm: bytes) -> str:
        """Take more PCM16; return the text so far."""
        audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768
        self.seconds += len(audio) / AUDIO_SAMPLE_RATE
        self._segment = np.concatenate([self._segment, audio])
        streamed = self._recognizer.stream(audio, self._stream)
        if len(self._segment) > SEGMENT_SECONDS * AUDIO_SAMPLE_RATE:
            cut = find_cut(self._segment)
            self._text = join_text(self._text, self._recognizer.recognize(self._segment[:cut]))
            self._segment = self._segment[cut:]
            self._stream = self._recognizer.new_stream()
            streamed = self._recognizer.stream(self._segment, self._stream)
        return join_text(self._text, streamed)

    def finish(self) -> str:
        return join_text(self._text, self._recognizer.recognize(self._segment))


class Server:
    """Serve recordings; all model work runs in order on one thread."""

    def __init__(self, recognizer: Recognizer, executor: ThreadPoolExecutor) -> None:
        self._recognizer = recognizer
        self._executor = executor

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        loop = asyncio.get_running_loop()

        def run(function, *args):
            return loop.run_in_executor(self._executor, function, *args)

        async def send(message: dict) -> None:
            writer.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
            await writer.drain()

        try:
            recording = await run(Recording, self._recognizer)
            shown, unread = "", b""
            while data := await asyncio.wait_for(reader.read(1 << 16), IDLE_TIMEOUT_SECONDS):
                unread += data
                whole = len(unread) - len(unread) % 2  # whole PCM16 samples
                text = await run(recording.add, unread[:whole])
                unread = unread[whole:]
                if text != shown:
                    shown = text
                    await send({"text": text, "final": False})
            ended = time.monotonic()
            await send({"text": await run(recording.finish), "final": True})
            logger.info(
                "Recognized %.1f s of audio; final text %.2f s after input ended",
                recording.seconds, time.monotonic() - ended,
            )
        except asyncio.TimeoutError:
            logger.warning("Dropped a recording that sent nothing for %d s", IDLE_TIMEOUT_SECONDS)
        except ConnectionError:
            logger.info("The app closed a recording")
        except Exception as error:
            logger.exception("Recognition failed")
            try:
                await send({"error": str(error) or type(error).__name__})
            except ConnectionError:
                pass
        finally:
            writer.close()


def _load(model: str) -> Recognizer:
    recognizer = Recognizer(model)
    # Warm up both kinds of decoding so the first recording is not slower.
    recording = Recording(recognizer)
    recording.add(bytes(AUDIO_SAMPLE_RATE * 2))
    recording.finish()
    return recognizer


async def _serve(server: Server, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)  # left by an instance that was killed
    listener = await asyncio.start_unix_server(server.handle, path=str(path))
    os.chmod(path, 0o600)
    stop = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    logger.info("Listening on %s", path)
    async with listener:
        await stop.wait()
    path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help="downloaded Hugging Face id or local directory (default: %(default)s)")
    parser.add_argument("--socket", type=Path, default=gpu_server_socket(),
                        help="Unix socket to listen on (default: %(default)s)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    # Use the downloaded model without asking the Hub: when it cannot be
    # reached, vLLM otherwise fails to start although the model is cached.
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    started = time.monotonic()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="model")
    recognizer = executor.submit(_load, args.model).result()
    logger.info("Loaded %s in %.0f s", args.model, time.monotonic() - started)
    asyncio.run(_serve(Server(recognizer, executor), args.socket))


if __name__ == "__main__":
    main()
