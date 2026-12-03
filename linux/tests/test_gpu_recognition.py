"""GPU recognition: the app's engine against the real server, with a scripted model."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("gi")
np = pytest.importorskip("numpy")

from doubao_murmur import gpu_recognition, gpu_server, local_recognition as local, transcription
from doubao_murmur.app_state import AppState
from doubao_murmur.session_status import SessionFault
from tests.test_local_recognition import LockedGLib, tone

HALF_SECOND = 8000  # samples


def silence(seconds):
    return tone(seconds, amplitude=0)


class FakeRecognizer:
    """Stream "听" and recognize "整" per half second of loud audio."""

    def __init__(self):
        self.error = None
        self.recognized = []  # seconds of each clip recognized whole

    def new_stream(self):
        return SimpleNamespace(loud=0)

    def stream(self, audio, state):
        if self.error is not None:
            raise self.error
        state.loud += int(np.count_nonzero(audio))
        return "听" * (state.loud // HALF_SECOND)

    def recognize(self, audio):
        self.recognized.append(len(audio) / 16000)
        loud = int(np.count_nonzero(audio)) // HALF_SECOND
        return "整" * loud + "。" if loud else ""


@pytest.fixture
def server(tmp_path, monkeypatch):
    """Serve on a temporary socket, on a thread like the real event loop."""
    path = tmp_path / "gpu.sock"
    monkeypatch.setattr(gpu_recognition, "gpu_server_socket", lambda: path)
    recognizer = FakeRecognizer()
    executor = ThreadPoolExecutor(max_workers=1)
    loop = asyncio.new_event_loop()
    listener = loop.run_until_complete(
        asyncio.start_unix_server(gpu_server.Server(recognizer, executor).handle, path=str(path))
    )
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield recognizer
    loop.call_soon_threadsafe(listener.close)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    executor.shutdown()


@pytest.fixture
def recorder(monkeypatch):
    glib = LockedGLib()
    monkeypatch.setattr(transcription, "GLib", glib)
    monkeypatch.setattr(local, "GLib", glib)
    audio = Mock()
    monkeypatch.setattr(transcription, "AudioCapture", lambda: audio)
    engine = gpu_recognition.GpuEngine()
    state = AppState()
    manager = transcription.TranscriptionManager(
        state, lambda callbacks: local.LocalRecognitionSession(callbacks, engine)
    )
    manager.on_paste = Mock()

    def settle():
        engine._executor.submit(lambda: None).result(5)
        glib.advance(0)

    def speak(pcm):
        audio.start.call_args.kwargs["on_audio_data"](pcm)

    def preview():
        glib.advance(gpu_recognition.GpuEngine.PREVIEW_INTERVAL_MS)
        settle()

    def preview_until(text):
        """Preview until the server's reply shows; it arrives asynchronously."""
        deadline = time.monotonic() + 5
        while state.transcription_text != text:
            assert time.monotonic() < deadline, state.transcription_text
            preview()
            time.sleep(0.01)

    yield SimpleNamespace(
        manager=manager, state=state, speak=speak, settle=settle,
        preview=preview, preview_until=preview_until,
    )
    engine.close()


def test_text_streams_while_speaking_and_the_final_text_is_recognized_whole(server, recorder):
    recorder.manager.handle_start()
    recorder.speak(tone(1))
    recorder.preview_until("听听")
    recorder.speak(tone(0.5))
    recorder.preview_until("听听听")

    recorder.manager.handle_stop()
    recorder.settle()
    recorder.manager.on_paste.assert_called_once_with("整整整。")
    assert server.recognized == [1.5]


def test_a_long_recording_is_cut_in_a_pause_and_each_part_recognized_whole(
    server, recorder, monkeypatch
):
    monkeypatch.setattr(gpu_server, "SEGMENT_SECONDS", 4)
    monkeypatch.setattr(gpu_server, "SPLIT_SEARCH_SECONDS", 2)
    recorder.manager.handle_start()
    pcm = tone(2.6) + silence(0.7) + tone(1.5)
    for start in range(0, len(pcm), 3200):  # 100 ms blocks, like the microphone
        recorder.speak(pcm[start:start + 3200])
        recorder.preview()
    recorder.preview_until("整整整整整。听听听")  # the first part is final once cut

    recorder.manager.handle_stop()
    recorder.settle()
    recorder.manager.on_paste.assert_called_once_with("整整整整整。整整整。")
    first, rest = server.recognized
    assert 2.6 < first < 3.3  # inside the pause
    assert first + rest == pytest.approx(4.8)


def test_recording_without_the_server_names_it(recorder, tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_recognition, "gpu_server_socket", lambda: tmp_path / "missing.sock")
    recorder.manager.handle_start()
    recorder.speak(tone(0.5))
    recorder.preview()

    assert recorder.state.session_status.fault == SessionFault.GPU_UNAVAILABLE
    recorder.manager.on_paste.assert_not_called()


def test_a_server_error_fails_the_recording(server, recorder):
    server.error = RuntimeError("CUDA out of memory")
    recorder.manager.handle_start()
    recorder.speak(tone(0.5))
    deadline = time.monotonic() + 5
    while recorder.state.session_status.fault is None:
        assert time.monotonic() < deadline
        recorder.preview()
        time.sleep(0.01)

    assert recorder.state.session_status.fault == SessionFault.RECOGNITION
    recorder.manager.on_paste.assert_not_called()
