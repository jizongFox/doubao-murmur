"""Streaming recognition with a scripted recognizer instead of sherpa-onnx."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("gi")

from doubao_murmur import local_recognition as local, streaming_recognition as streaming, transcription
from doubao_murmur.app_state import AppState, RecordingState
from tests.test_local_recognition import LockedGLib, tone

WORD = 8000  # samples: the fake hears one word per 0.5 s of loud audio


def silence(seconds):
    return tone(seconds, amplitude=0)


class FakeStream:
    def __init__(self):
        self.samples, self.decoded, self.finished = [], 0, False
        self.text, self.quiet = "", 0.0

    def accept_waveform(self, rate, samples):
        assert rate == 16000
        self.samples.extend(samples)

    def input_finished(self):
        self.finished = True


class FakeRecognizer:
    """Emit the next scripted word per loud block; 1.2 s of quiet ends a sentence."""

    def __init__(self, words):
        self.words = list(words)
        self.blocks = 0

    def create_stream(self):
        return FakeStream()

    def is_ready(self, stream):
        pending = len(stream.samples) - stream.decoded
        return pending >= WORD or (stream.finished and pending > 0)

    def decode_stream(self, stream):
        block = stream.samples[stream.decoded:stream.decoded + WORD]
        stream.decoded += len(block)
        self.blocks += 1
        if max(abs(s) for s in block) > 0.1:
            stream.text += self.words.pop(0)
            stream.quiet = 0.0
        else:
            stream.quiet += len(block) / 16000

    def is_endpoint(self, stream):
        return bool(stream.text) and stream.quiet >= 1.2

    def get_result(self, stream):
        return stream.text

    def reset(self, stream):
        stream.text, stream.quiet = "", 0.0


class FakePunctuation:
    def add_punctuation(self, text):
        return text + "。"


@pytest.fixture
def recorder(monkeypatch):
    glib = LockedGLib()
    monkeypatch.setattr(transcription, "GLib", glib)
    monkeypatch.setattr(local, "GLib", glib)
    audio = Mock()
    monkeypatch.setattr(transcription, "AudioCapture", lambda: audio)
    recognizer = FakeRecognizer(["你好", "世界", "再见", "朋友"])
    monkeypatch.setattr(streaming, "_create_models", lambda: (recognizer, FakePunctuation()))
    engine = streaming.StreamingEngine()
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
        glib.advance(streaming.StreamingEngine.PREVIEW_INTERVAL_MS)
        settle()

    yield SimpleNamespace(
        manager=manager, state=state, recognizer=recognizer,
        speak=speak, settle=settle, preview=preview,
    )
    engine.close()


def test_words_appear_while_speaking_and_the_last_sentence_is_punctuated(recorder):
    recorder.manager.handle_start()
    recorder.speak(tone(1))
    recorder.preview()
    assert recorder.state.transcription_text == "你好世界"
    recorder.speak(tone(0.5))
    recorder.preview()
    assert recorder.state.transcription_text == "你好世界再见"
    assert recorder.state.recording_state == RecordingState.RECORDING

    recorder.manager.handle_stop()
    recorder.settle()
    recorder.manager.on_paste.assert_called_once_with("你好世界再见。")


def test_a_pause_ends_and_punctuates_a_sentence_while_recording(recorder):
    recorder.manager.handle_start()
    recorder.speak(tone(0.5) + silence(1.5))
    recorder.preview()
    assert recorder.state.transcription_text == "你好。"
    recorder.speak(tone(0.5))
    recorder.preview()
    assert recorder.state.transcription_text == "你好。世界"

    recorder.manager.handle_stop()
    recorder.settle()
    recorder.manager.on_paste.assert_called_once_with("你好。世界。")


def test_recording_without_speech_has_no_text(recorder):
    recorder.manager.handle_start()
    recorder.speak(silence(3))
    recorder.manager.handle_stop()
    recorder.settle()

    recorder.manager.on_paste.assert_not_called()
    assert recorder.state.session_status.fault is not None


def test_cancel_stops_decoding(recorder):
    recorder.manager.handle_start()
    recorder.speak(tone(1))
    recorder.manager.handle_cancel()
    for _ in range(5):
        recorder.preview()

    assert recorder.recognizer.blocks == 0


def test_english_capitals_become_lower_case_except_single_letters():
    assert streaming._tidy("I WANT TO SEE THE PR 和 API") == "I want to see the pr 和 api"
