"""Qwen3-ASR 1.7B on an NVIDIA GPU, through the server in gpu_server.py.

The server runs in its own environment and keeps the model in GPU memory
(linux/README.md explains the setup). This engine streams each recording's
audio to it over a Unix socket and shows the text it sends back.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from dataclasses import dataclass

from doubao_murmur.config import AUDIO_SAMPLE_RATE, gpu_server_socket
from doubao_murmur.local_recognition import EngineFault, ModelEngine
from doubao_murmur.session_status import SessionFault

logger = logging.getLogger(__name__)

SEND_TIMEOUT_SECONDS = 5
# The server recognizes the last segment (at most ~15 s) whole after input
# ends, which took well under a second on an RTX 5080 Laptop.
FINAL_TIMEOUT_SECONDS = 30


class _Connection:
    """One recording's link to the server."""

    def __init__(self) -> None:
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._socket.connect(str(gpu_server_socket()))
        except OSError as error:
            self._socket.close()
            raise EngineFault(SessionFault.GPU_UNAVAILABLE) from error
        self._unread = b""
        self.text = ""
        self.final = False

    def send(self, pcm: bytes) -> None:
        self._socket.settimeout(SEND_TIMEOUT_SECONDS)
        self._socket.sendall(pcm)

    def end_input(self) -> None:
        self._socket.shutdown(socket.SHUT_WR)

    def receive(self, timeout: float) -> None:
        """Read the messages that arrive within timeout; 0 reads those already here."""
        self._socket.settimeout(timeout)
        while not self.final:
            try:
                data = self._socket.recv(1 << 16)
            except BlockingIOError:
                return
            if not data:
                raise ConnectionError("the GPU server closed the recording")
            *lines, self._unread = (self._unread + data).split(b"\n")
            for line in lines:
                message = json.loads(line)
                if "error" in message:
                    raise RuntimeError(f"GPU server: {message['error']}")
                self.text, self.final = message["text"], message["final"]

    def close(self) -> None:
        self._socket.close()


@dataclass
class _Progress:
    """One recording's connection; used only on the engine thread."""

    connection: _Connection | None = None
    sent: int = 0   # bytes of audio sent to the server
    shown: str = ""  # text last returned as a preview


class GpuEngine(ModelEngine):
    """Stream audio to the GPU server and show the text it returns."""

    PREVIEW_INTERVAL_MS = 100  # each preview sends the audio recorded since the last

    def new_progress(self) -> _Progress:
        return _Progress()

    def _load_models(self) -> None:
        pass  # The model lives in the server.

    def _preview(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> str | None:
        if stop.is_set():
            _disconnect(progress)
            return None
        try:
            connection = _send(progress, pcm)
            connection.receive(timeout=0)
        except Exception:
            _disconnect(progress)
            raise
        if connection.text == progress.shown:
            return None
        progress.shown = connection.text
        return connection.text

    def _finish(self, progress: _Progress, pcm: bytes, stop: threading.Event) -> str:
        if stop.is_set():
            _disconnect(progress)
            return ""
        ended = time.monotonic()
        try:
            connection = _send(progress, pcm)
            connection.end_input()
            connection.receive(timeout=FINAL_TIMEOUT_SECONDS)
        finally:
            _disconnect(progress)
        logger.info(
            "GPU ASR finished %.1f s of audio %.2f s after input ended",
            len(pcm) / (AUDIO_SAMPLE_RATE * 2), time.monotonic() - ended,
        )
        return connection.text


def _send(progress: _Progress, pcm: bytes) -> _Connection:
    """Send the audio not sent yet, connecting first if needed."""
    if progress.connection is None:
        progress.connection = _Connection()
    progress.connection.send(pcm[progress.sent:])
    progress.sent = len(pcm)
    return progress.connection


def _disconnect(progress: _Progress) -> None:
    if progress.connection is not None:
        progress.connection.close()
        progress.connection = None
