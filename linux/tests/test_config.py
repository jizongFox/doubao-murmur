"""Tests for config module."""

import os
from pathlib import Path

import pytest

from doubao_murmur.config import (
    AUDIO_BLOCKSIZE,
    AUDIO_CHANNELS,
    AUDIO_SAMPLE_RATE,
    AUTH_ERROR_CODES,
    AUTH_ERROR_KEYWORDS,
    RECOGNITION_BACKEND_DOUBAO,
    RECOGNITION_BACKEND_LOCAL,
    RECORDING_MODE_HOLD,
    RECORDING_MODE_TOGGLE,
    WSS_BASE_URL,
    Settings,
    get_config_dir,
    get_params_path,
    get_settings_path,
    load_settings,
    save_settings,
)


def test_wss_url():
    assert WSS_BASE_URL == "wss://ws-samantha.doubao.com/samantha/audio/asr"


def test_audio_params():
    assert AUDIO_SAMPLE_RATE == 16000
    assert AUDIO_CHANNELS == 1
    assert AUDIO_BLOCKSIZE == 1600


def test_auth_error_codes():
    assert AUTH_ERROR_CODES == {709599054, 710012001, 710022013}
    assert "cookie" in AUTH_ERROR_KEYWORDS
    assert "auth" in AUTH_ERROR_KEYWORDS
    assert "session" in AUTH_ERROR_KEYWORDS


def test_get_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    config_dir = get_config_dir()
    assert config_dir == tmp_path / "doubao-murmur"
    assert config_dir.exists()


def test_get_params_path(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = get_params_path()
    assert path == tmp_path / "doubao-murmur" / "asr_params.json"


def test_settings_default_and_persist_together(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    assert load_settings() == Settings(RECORDING_MODE_TOGGLE, RECOGNITION_BACKEND_DOUBAO)

    save_settings(Settings(RECORDING_MODE_HOLD, RECOGNITION_BACKEND_LOCAL))
    assert load_settings() == Settings(RECORDING_MODE_HOLD, RECOGNITION_BACKEND_LOCAL)


@pytest.mark.parametrize("content", [
    '{"recording_mode": "unknown", "recognition_backend": "cloud"}', "[]", "{",
])
def test_invalid_settings_fall_back_to_defaults(tmp_path, monkeypatch, content):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    get_settings_path().write_text(content)

    assert load_settings() == Settings()


def test_invalid_value_keeps_other_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    get_settings_path().write_text('{"recording_mode": "hold", "recognition_backend": "cloud"}')

    assert load_settings() == Settings(RECORDING_MODE_HOLD, RECOGNITION_BACKEND_DOUBAO)


@pytest.mark.parametrize("settings", [
    Settings(recording_mode="unknown"), Settings(recognition_backend="cloud"),
])
def test_unknown_setting_is_not_saved(tmp_path, monkeypatch, settings):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    with pytest.raises(ValueError):
        save_settings(settings)
    assert not get_settings_path().exists()
