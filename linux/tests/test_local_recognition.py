"""Local recognition with a scripted recognizer instead of sherpa-onnx."""

import array
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("gi")

from doubao_murmur import app as app_module, local_recognition as local, qwen_recognition as qwen, transcription
from doubao_murmur.app_state import AppState, LoginStatus, RecordingState
from doubao_murmur.config import (
    AUDIO_SAMPLE_RATE,
    RECOGNITION_BACKEND_DOUBAO,
    RECORDING_MODE_HOLD,
    SESSION_NOTICE_DURATION,
    Settings,
    load_settings,
    save_settings,
)
from doubao_murmur.session_status import ConnectionPhase, SessionFault
from tests.test_transcription import FakeGLib


def tone(seconds, amplitude=16384):
    return array.array("h", [amplitude] * round(seconds * AUDIO_SAMPLE_RATE)).tobytes()


def duration(pcm):
    return len(pcm) / (AUDIO_SAMPLE_RATE * 2)


class FakeStream:
    def accept_waveform(self, rate, samples):
        self.rate, self.samples = rate, samples


class LockedGLib(FakeGLib):
    """FakeGLib that the engine thread can post callbacks to."""

    def __init__(self):
        super().__init__()
        self.lock = threading.RLock()

    def timeout_add(self, *args):
        with self.lock:
            return super().timeout_add(*args)

    def source_remove(self, source_id):
        with self.lock:
            return super().source_remove(source_id)

    def advance(self, milliseconds):
        with self.lock:
            return super().advance(milliseconds)


class FakeRecognizer:
    """Return scripted text per chunk; optionally hold each decode at a gate."""

    def __init__(self):
        self.texts = []
        self.decoded = []  # (seconds, first sample) per chunk
        self.error = None
        self.gate = None
        self.decoding = threading.Event()

    def create_stream(self):
        return FakeStream()

    def decode_stream(self, stream):
        self.decoding.set()
        if self.gate is not None:
            assert self.gate.wait(5)
        if self.error is not None:
            raise self.error
        assert stream.rate == AUDIO_SAMPLE_RATE
        self.decoded.append((len(stream.samples) / stream.rate, stream.samples[0]))
        stream.result = SimpleNamespace(text=self.texts.pop(0))


class FakeVad:
    """Hear speech in any window louder than a fixed level."""

    def __init__(self):
        self.heard = False

    def reset(self):
        self.heard = False

    def accept_waveform(self, samples):
        assert len(samples) == qwen._VAD_WINDOW
        self.heard = self.heard or max(abs(s) for s in samples) > 0.1

    def is_speech_detected(self):
        return self.heard

    def flush(self):
        pass

    def empty(self):
        return not self.heard


@pytest.fixture
def recorder(monkeypatch):
    glib = LockedGLib()
    monkeypatch.setattr(transcription, "GLib", glib)
    monkeypatch.setattr(local, "GLib", glib)
    monkeypatch.setattr(transcription.time, "monotonic", lambda: glib.now / 1000)
    audio = Mock()
    monkeypatch.setattr(transcription, "AudioCapture", lambda: audio)
    recognizer = FakeRecognizer()
    punctuation = Mock()
    punctuation.add_punctuation.side_effect = lambda text: text  # hears no sentence end
    loads, load_failures = [], []

    def create_models():
        loads.append(recognizer)
        if load_failures:
            raise load_failures.pop(0)
        return recognizer, FakeVad(), punctuation

    monkeypatch.setattr(qwen, "_create_models", create_models)
    engine = qwen.QwenEngine()
    state = AppState()
    state.login_status = LoginStatus.NOT_LOGGED_IN
    manager = transcription.TranscriptionManager(
        state, lambda callbacks: local.LocalRecognitionSession(callbacks, engine)
    )
    manager.on_paste = Mock()
    manager.on_copy = Mock()
    manager.on_overlay_hide = Mock()

    def speak(pcm):
        audio.start.call_args.kwargs["on_audio_data"](pcm)

    def settle():
        # Engine callbacks run before its next job; theirs then post to GTK.
        engine._executor.submit(lambda: None).result(5)
        glib.advance(0)

    def preview():
        glib.advance(qwen.QwenEngine.PREVIEW_INTERVAL_MS)
        settle()

    shown = []
    state.connect("transcription-text-changed", lambda _state, text: shown.append(text))
    yield SimpleNamespace(
        manager=manager, state=state, glib=glib, audio=audio, recognizer=recognizer,
        loads=loads, load_failures=load_failures, speak=speak, settle=settle,
        preview=preview, shown=shown,
    )
    engine.close()


def record(recorder, pcm):
    recorder.manager.handle_start()
    recorder.speak(pcm)
    recorder.manager.handle_stop()
    recorder.settle()


def test_recording_is_recognized_after_input_ends_without_login(recorder):
    recorder.recognizer.texts = ["本地识别的全文\n"]
    recorder.manager.handle_start()
    assert recorder.state.recording_state == RecordingState.RECORDING
    recorder.speak(tone(1))
    recorder.speak(tone(0.5))
    recorder.settle()

    recorder.manager.handle_stop()
    assert recorder.state.recording_state == RecordingState.STOPPING
    assert recorder.state.session_status.phase == ConnectionPhase.RECOGNIZING
    recorder.settle()

    recorder.manager.on_paste.assert_called_once_with("本地识别的全文")
    assert recorder.recognizer.decoded == [(1.5, 0.5)]
    assert recorder.state.recording_state == RecordingState.IDLE
    assert recorder.state.login_status == LoginStatus.NOT_LOGGED_IN


def test_text_invented_after_the_end_of_text_token_is_dropped(recorder):
    recorder.recognizer.texts = [
        "这。<|endoftext|>Human Rights Watch（人权观察）是美国一家独立的国际人权组织。"
    ]
    record(recorder, tone(1))

    recorder.manager.on_paste.assert_called_once_with("这。")


def test_model_loads_once_for_later_recordings(recorder):
    recorder.recognizer.texts = ["第一次", "第二次"]
    record(recorder, tone(1))
    record(recorder, tone(1))

    assert len(recorder.loads) == 1
    assert [call.args for call in recorder.manager.on_paste.call_args_list] == [
        ("第一次",), ("第二次",),
    ]


def test_unavailable_model_ends_recording_at_once_and_is_retried(recorder):
    recorder.load_failures.append(ModuleNotFoundError("No module named 'sherpa_onnx'"))
    recorder.manager.handle_start()
    recorder.speak(tone(1))
    recorder.settle()

    assert recorder.state.recording_state == RecordingState.IDLE
    assert recorder.state.session_status.fault == SessionFault.LOCAL_UNAVAILABLE
    recorder.audio.stop.assert_called_once()
    recorder.manager.on_paste.assert_not_called()

    recorder.recognizer.texts = ["模型已就绪"]
    record(recorder, tone(1))
    assert len(recorder.loads) == 2
    recorder.manager.on_paste.assert_called_once_with("模型已就绪")


@pytest.mark.parametrize("text, fault", [
    ("", SessionFault.NO_TEXT),
    (None, SessionFault.RECOGNITION),
])
def test_empty_or_failed_recognition_shows_notice_without_pasting(recorder, text, fault):
    if text is None:
        recorder.recognizer.error = RuntimeError("decoder failed")
    else:
        recorder.recognizer.texts = [text]
    record(recorder, tone(1))

    assert recorder.state.session_status.fault == fault
    assert recorder.state.recording_state == RecordingState.IDLE
    recorder.manager.on_paste.assert_not_called()
    recorder.glib.advance(int(SESSION_NOTICE_DURATION * 1000))
    recorder.manager.on_overlay_hide.assert_called_once()


def test_cancel_skips_remaining_chunks_and_frees_engine_for_next_recording(recorder):
    recorder.recognizer.texts = ["被取消的第一段", "下一次录音"]
    recorder.recognizer.gate = threading.Event()
    recorder.manager.handle_start()
    recorder.speak(tone(4 * qwen.CHUNK_SECONDS))  # several chunks
    recorder.manager.handle_stop()
    assert recorder.recognizer.decoding.wait(5)

    recorder.manager.handle_cancel()
    recorder.recognizer.gate.set()
    recorder.settle()
    assert len(recorder.recognizer.decoded) == 1
    assert recorder.state.recording_state == RecordingState.IDLE
    assert recorder.state.session_status.fault is None
    recorder.manager.on_paste.assert_not_called()

    record(recorder, tone(1))
    recorder.manager.on_paste.assert_called_once_with("下一次录音")


def test_recording_without_speech_is_not_recognized(recorder):
    record(recorder, tone(5, amplitude=1000))  # steady noise the VAD rejects

    assert recorder.recognizer.decoded == []
    assert recorder.state.session_status.fault == SessionFault.NO_TEXT
    recorder.manager.on_paste.assert_not_called()


def test_long_recording_skips_chunks_without_speech(recorder):
    recorder.recognizer.texts = ["只有开头在说话"]
    speech = qwen.CHUNK_SECONDS - qwen.SPLIT_SEARCH_SECONDS + 1  # the first cut follows it
    record(recorder, tone(speech) + tone(2 * qwen.CHUNK_SECONDS, amplitude=1000))

    assert len(recorder.recognizer.decoded) == 1
    recorder.manager.on_paste.assert_called_once_with("只有开头在说话")


@pytest.mark.parametrize("texts, expected", [
    (["交给豆包进行一个。", "远端的整理。"], "交给豆包进行一个，远端的整理。"),
    (["First part.", "second part"], "First part. second part"),
    (["English ends", "中文开头"], "English ends中文开头"),
])
def test_long_recording_joins_chunk_transcripts(recorder, texts, expected):
    recorder.recognizer.texts = list(texts)
    record(recorder, tone(qwen.CHUNK_SECONDS + 2))

    recorder.manager.on_paste.assert_called_once_with(expected)


@pytest.mark.parametrize("left, right, heard, expected", [
    ("今天很忙。", "明天再说。", "今天很忙，明天再说。", "今天很忙，明天再说。"),
    ("已经做完了。", "你可以测试。", "已经做完了。你可以测试。", "已经做完了。你可以测试。"),
    ("能看一下吗。", "有点奇怪。", "能看一下吗？有点奇怪。", "能看一下吗。有点奇怪。"),
    # Without any mark, two dictated numbers would run together.
    ("号码七五五七。", "一三五八。", "号码七五五七一三五八。", "号码七五五七，一三五八。"),
    # The model spaces out Latin text; only its mark at the cut is used.
    ("用 Qwen3-ASR 识别。", "然后整理。", "用Qwen3 ASR识别，然后整理。", "用 Qwen3-ASR 识别，然后整理。"),
])
def test_punctuation_model_decides_whether_a_full_stop_at_a_cut_stays(left, right, heard, expected):
    punctuation = Mock()
    punctuation.add_punctuation.return_value = heard
    assert qwen._join_chunks(left, right, punctuation) == expected


@pytest.mark.parametrize("left, right, expected", [
    ("错误率是 3.5%。", "文档里写了。", "错误率是 3.5%。文档里写了。"),
    ("已经写了。", "README 里有。", "已经写了。README 里有。"),
    ("能看一下吗？", "有点奇怪。", "能看一下吗？有点奇怪。"),
    ("。", "第一段。", "。第一段。"),
    ("", "第一段。", "第一段。"),
    ("第一段。", "", "第一段。"),
])
def test_other_chunk_ends_are_joined_unchanged(left, right, expected):
    punctuation = Mock()
    assert qwen._join_chunks(left, right, punctuation) == expected
    punctuation.add_punctuation.assert_not_called()


def test_full_stops_stay_when_the_punctuation_model_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "sherpa_onnx", Mock())
    monkeypatch.setattr(qwen, "load_punctuation", Mock(side_effect=RuntimeError("no file")))

    _recognizer, _vad, punctuation = qwen._create_models()

    assert punctuation is None
    assert qwen._join_chunks("第一段。", "第二段。", punctuation) == "第一段。第二段。"


@pytest.mark.parametrize("text, expected", [
    ("嗯，把语音识别出来。", "把语音识别出来。"),
    ("照顾好各种呃，不合适的情况。", "照顾好各种不合适的情况。"),
    ("我想，嗯，去看看。", "我想，去看看。"),
    ("好了嗯。", "好了。"),
    ("是吗？嗯。", "是吗？"),
    ("嗯。", "嗯。"),
    ("嗯？", "嗯？"),
])
def test_final_text_drops_hesitations_unless_nothing_else_was_said(recorder, text, expected):
    recorder.recognizer.texts = [text]
    record(recorder, tone(1))

    recorder.manager.on_paste.assert_called_once_with(expected)


def test_previews_show_text_while_recording_and_final_text_replaces_them(recorder):
    recorder.recognizer.texts = ["预览一", "预览二", "最终全文"]
    recorder.manager.handle_start()
    recorder.speak(tone(2))
    recorder.preview()
    assert recorder.state.transcription_text == "预览一"
    assert recorder.state.recording_state == RecordingState.RECORDING
    recorder.speak(tone(1))
    recorder.preview()
    assert recorder.state.transcription_text == "预览二"

    recorder.manager.handle_stop()
    recorder.settle()
    recorder.manager.on_paste.assert_called_once_with("最终全文")
    assert [seconds for seconds, _ in recorder.recognizer.decoded] == [2.0, 3.0, 3.0]


def test_previews_drop_hesitations_too(recorder):
    recorder.recognizer.texts = ["嗯，预览一"]
    recorder.manager.handle_start()
    recorder.speak(tone(2))
    recorder.preview()
    assert recorder.state.transcription_text == "预览一"


def test_previews_wait_while_no_speech_is_heard(recorder):
    recorder.recognizer.texts = ["开始说话了"]
    recorder.manager.handle_start()
    recorder.speak(tone(2, amplitude=1000))
    recorder.preview()
    recorder.preview()
    assert recorder.recognizer.decoded == []

    recorder.speak(tone(1))
    recorder.preview()
    assert recorder.state.transcription_text == "开始说话了"


def test_long_recording_finalizes_chunks_while_recording(recorder):
    recorder.recognizer.texts = ["第一段", "预览", "结尾"]
    recorder.manager.handle_start()
    recorder.speak(tone(qwen.CHUNK_SECONDS + 2))
    recorder.preview()
    assert recorder.state.transcription_text == "第一段预览"

    recorder.manager.handle_stop()
    recorder.settle()
    recorder.manager.on_paste.assert_called_once_with("第一段结尾")
    first = qwen.CHUNK_SECONDS - qwen.SPLIT_SEARCH_SECONDS + 0.05  # where a steady tone is cut
    rest = qwen.CHUNK_SECONDS + 2 - first
    assert [round(seconds, 2) for seconds, _ in recorder.recognizer.decoded] == [
        round(first, 2), round(rest, 2), round(rest, 2),
    ]


def test_preview_running_at_stop_is_never_shown(recorder):
    recorder.recognizer.texts = ["过时的预览", "最终全文"]
    recorder.recognizer.gate = threading.Event()
    recorder.manager.handle_start()
    recorder.speak(tone(2))
    recorder.glib.advance(qwen.QwenEngine.PREVIEW_INTERVAL_MS)
    assert recorder.recognizer.decoding.wait(5)

    recorder.manager.handle_stop()
    recorder.recognizer.gate.set()
    recorder.settle()
    recorder.manager.on_paste.assert_called_once_with("最终全文")
    assert "过时的预览" not in recorder.shown


def test_failed_preview_ends_recording(recorder):
    recorder.recognizer.error = RuntimeError("decoder failed")
    recorder.manager.handle_start()
    recorder.speak(tone(2))
    recorder.preview()

    assert recorder.state.session_status.fault == SessionFault.RECOGNITION
    assert recorder.state.recording_state == RecordingState.IDLE


def test_cancel_stops_previews(recorder):
    recorder.manager.handle_start()
    recorder.speak(tone(2))
    recorder.manager.handle_cancel()
    for _ in range(4):
        recorder.preview()

    assert recorder.recognizer.decoded == []


@pytest.fixture
def app_with(monkeypatch, tmp_path):
    """Build the app's components around a saved backend choice."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for name in ("Overlay", "KeyboardWindow", "TrayIcon", "HotkeyManager", "TextDelivery"):
        monkeypatch.setattr(app_module, name, Mock())
    monkeypatch.setattr(app_module.X11KeyListener, "is_available", lambda: False)
    monkeypatch.setattr(app_module.EvdevListener, "is_available", lambda: False)
    monkeypatch.setattr(transcription, "AudioCapture", Mock())
    engine_type = Mock()
    engine_type.return_value.PREVIEW_INTERVAL_MS = 250
    monkeypatch.setattr(app_module, "QwenEngine", engine_type)

    def build(settings):
        save_settings(settings)
        app = app_module.DoubaoMurmurApp()
        app._show_login = Mock()
        app._setup_components()
        return app

    return build


def test_app_records_locally_without_login_and_releases_model_on_switch(app_with):
    app = app_with(Settings(RECORDING_MODE_HOLD, "local"))
    engine = app_module.QwenEngine.return_value
    manager = app.transcription_manager
    tray = app_module.TrayIcon.call_args.kwargs
    assert ("local", "本地识别：千问 Qwen3-ASR（更准，离线）") in tray["recognition_backends"]
    assert ("streaming", "本地流式识别：Zipformer（更快，离线）") in tray["recognition_backends"]
    assert ("gpu", "GPU 流式识别：千问 Qwen3-ASR 1.7B（最准，需 NVIDIA 显卡）") in tray["recognition_backends"]
    assert tray["recognition_backend"] == "local"
    app_module.TrayIcon.return_value.start.assert_called_once_with(show_window=False)

    manager.handle_start()
    assert app.app_state.login_status == LoginStatus.NOT_LOGGED_IN
    assert app.app_state.recording_state == RecordingState.RECORDING
    engine.load.assert_called_once_with()
    app._show_login.assert_not_called()
    manager.handle_cancel()

    tray["on_recognition_backend_changed"](RECOGNITION_BACKEND_DOUBAO)
    engine.close.assert_called_once_with()
    assert load_settings() == Settings(RECORDING_MODE_HOLD, RECOGNITION_BACKEND_DOUBAO)
    manager.handle_start()
    app._show_login.assert_called_once_with()
    assert app.app_state.recording_state == RecordingState.IDLE
    assert app_module.QwenEngine.call_count == 1


def test_refining_text_can_be_switched_on_only_when_available(app_with, monkeypatch):
    monkeypatch.setattr(app_module.Gtk, "MessageDialog", Mock())
    available = Mock(return_value=False)
    monkeypatch.setattr(app_module.refinement, "is_available", available)
    app = app_with(Settings(recognition_backend="local"))
    switch = app_module.TrayIcon.call_args.kwargs["on_refine_text_changed"]

    assert switch(True) is False
    app_module.Gtk.MessageDialog.assert_called_once()
    assert app.transcription_manager.refine is None
    assert load_settings().refine_text is False

    available.return_value = True
    assert switch(True) is True
    assert app.transcription_manager.refine is app_module.refinement.refine_text
    assert load_settings() == Settings(recognition_backend="local", refine_text=True)

    assert switch(False) is True
    assert app.transcription_manager.refine is None


def test_saved_refinement_choice_applies_at_startup(app_with):
    app = app_with(Settings(recognition_backend="local", refine_text=True))

    assert app_module.TrayIcon.call_args.kwargs["refine_text"] is True
    assert app.transcription_manager.refine is app_module.refinement.refine_text


def test_unknown_saved_backend_falls_back_to_doubao_login(app_with):
    app = app_with(Settings(recognition_backend="removed-backend"))

    assert app_module.TrayIcon.call_args.kwargs["recognition_backend"] == RECOGNITION_BACKEND_DOUBAO
    app_module.TrayIcon.return_value.start.assert_called_once_with(show_window=True)
    app.transcription_manager.handle_start()
    app._show_login.assert_called_once_with()


def test_chunks_are_cut_inside_pauses_not_between_words():
    # A quiet 700 ms pause, and later one frame of digital silence that is
    # quieter but lies between two words; both inside the search window.
    pause_at = qwen.CHUNK_SECONDS - qwen.SPLIT_SEARCH_SECONDS + 0.5
    between_words = qwen.CHUNK_SECONDS - 1.0
    pcm = bytearray(
        tone(pause_at) + tone(0.7, amplitude=100)
        + tone(qwen.CHUNK_SECONDS + 2 - pause_at - 0.7)
    )
    start = round(between_words * AUDIO_SAMPLE_RATE) * 2
    pcm[start:start + qwen._FRAME_BYTES] = tone(0.1, amplitude=0)
    pcm = bytes(pcm)

    cut = duration(pcm[:qwen._find_cut(pcm)])

    assert pause_at < cut < pause_at + 0.7
