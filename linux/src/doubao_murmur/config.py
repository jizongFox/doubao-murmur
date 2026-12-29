"""Constants and configuration for Doubao Murmur Linux port.

Mirrors the fixed parameters from the macOS DoubaoASRClient.swift.
"""

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# --- Doubao ASR WebSocket ---

WSS_BASE_URL = "wss://ws-samantha.doubao.com/samantha/audio/asr"

FIXED_QUERY_PARAMS = {
    "version_code": "20800",
    "language": "zh",
    "device_platform": "web",
    "aid": "497858",
    "real_aid": "497858",
    "pkg_type": "release_version",
    "pc_version": "3.12.3",
    "region": "",
    "sys_region": "",
    "samantha_web": "1",
    "use-olympus-account": "1",
    "format": "pcm",
}

ORIGIN = "https://www.doubao.com"
LOGIN_URL = "https://www.doubao.com/chat"

# --- Audio capture ---

AUDIO_SAMPLE_RATE = 16000
AUDIO_CHANNELS = 1
AUDIO_DTYPE = "int16"
AUDIO_BLOCKSIZE = 1600  # samples per callback (100ms at 16kHz)

# --- Auth error detection ---

# 709599054: "Invalid". 710012001: "login invalid", the HTTP 200 body that
# answers the handshake when the cookie is not a login at all. 710022013:
# "tourist reach limited", sometimes sent once right before the server closes
# a connection whose login has expired.
AUTH_ERROR_CODES = frozenset({709599054, 710012001, 710022013})
AUTH_ERROR_KEYWORDS = [
    "cookie", "auth", "login", "session", "unauthorized", "expired",
]

# --- Paths ---

CONFIG_DIR_NAME = "doubao-murmur"
PARAMS_FILE = "asr_params.json"
KEYBOARD_FILE = "keyboard.json"
OVERLAY_FILE = "overlay.json"
SETTINGS_FILE = "settings.json"

RECORDING_MODE_TOGGLE = "toggle"
RECORDING_MODE_HOLD = "hold"
RECORDING_MODES = {RECORDING_MODE_TOGGLE, RECORDING_MODE_HOLD}

RECOGNITION_BACKEND_DOUBAO = "doubao"  # the default; the app lists every backend


@dataclass(frozen=True)
class Settings:
    """User choices stored in settings.json."""

    recording_mode: str = RECORDING_MODE_TOGGLE
    recognition_backend: str = RECOGNITION_BACKEND_DOUBAO
    refine_text: bool = False


def gpu_server_socket() -> Path:
    """The Unix socket on which gpu_server.py serves recognition."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return Path(runtime_dir) / f"{CONFIG_DIR_NAME}-gpu.sock"


def get_config_dir() -> Path:
    """Get the XDG config directory for the app."""
    config_home = os.environ.get(
        "XDG_CONFIG_HOME", str(Path.home() / ".config")
    )
    app_dir = Path(config_home) / CONFIG_DIR_NAME
    app_dir.mkdir(parents=True, exist_ok=True)
    return app_dir


def get_params_path() -> Path:
    """Get the path to the ASR params JSON file."""
    return get_config_dir() / PARAMS_FILE


def get_keyboard_config_path() -> Path:
    """Get the path to the on-screen keyboard geometry JSON file."""
    return get_config_dir() / KEYBOARD_FILE


def get_overlay_config_path() -> Path:
    """Get the path to the overlay window position JSON file."""
    return get_config_dir() / OVERLAY_FILE


def get_settings_path() -> Path:
    """Get the path to user-facing application settings."""
    return get_config_dir() / SETTINGS_FILE


def load_settings() -> Settings:
    """Load settings; a missing or invalid value keeps its default."""
    path = get_settings_path()
    if not path.exists():
        return Settings()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        mode = data.get("recording_mode")
        backend = data.get("recognition_backend")
        refine_text = data.get("refine_text")
    except (OSError, ValueError, AttributeError) as e:
        logger.warning("Could not load settings: %s", e)
        return Settings()
    return Settings(
        recording_mode=mode if mode in RECORDING_MODES else RECORDING_MODE_TOGGLE,
        recognition_backend=(
            backend if isinstance(backend, str) else RECOGNITION_BACKEND_DOUBAO
        ),
        refine_text=refine_text is True,
    )


def save_settings(settings: Settings) -> None:
    """Persist every setting together so no writer drops another's value."""
    if settings.recording_mode not in RECORDING_MODES:
        raise ValueError(f"Unknown recording mode: {settings.recording_mode}")
    data = json.dumps(asdict(settings), indent=2)
    get_settings_path().write_text(data, encoding="utf-8")


# --- Timeouts ---

SESSION_NOTICE_DURATION = 4.0  # keep diagnostics visible after releasing resources
# Trailing digital silence flushed when recording stops. The service emits one
# result per audio message and withholds the last word until more audio arrives,
# so without this padding the tail of the utterance is never transcribed.
# Measured: losing ~150ms of tail audio costs the final two characters, and
# ~100ms of silence recovers them; 200ms leaves margin.
STOP_TRAILING_SILENCE_MS = 200
DEBOUNCE_INTERVAL = 0.3  # seconds
PASTE_DELAY = 0.05  # seconds between copy and paste simulation

# --- Overlay UI ---

OVERLAY_WIDTH = 760
OVERLAY_HEIGHT = 88
# Transcription text wraps within this many "characters" (Pango's average
# char-width unit ~= the old 760px text column) and the overlay grows in
# height up to OVERLAY_MAX_LINES before the oldest words scroll off.
OVERLAY_TEXT_CHARS = 88
OVERLAY_MAX_LINES = 5

# --- User-Agent for WebView ---

WEBVIEW_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
