"""UI-independent diagnostics for one voice session.

The active backend reports diagnostics; the controller publishes snapshots on GTK.
Times use a monotonic clock; absent responses do not imply a broken network.
Recording controls remain governed by RecordingState, not these diagnostics.
"""

from dataclasses import dataclass
from enum import Enum


class ConnectionPhase(Enum):
    IDLE = "idle"
    PARAMETERS = "parameters"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECOGNIZING = "recognizing"
    REFINING = "refining"
    CLOSED = "closed"


class SessionFault(Enum):
    MICROPHONE = "microphone"
    PARAMETERS = "parameters"
    CREDENTIAL_SAVE = "credential_save"
    PARAMETER_TIMEOUT = "parameter_timeout"
    CONNECTION_TIMEOUT = "connection_timeout"
    RESPONSE_TIMEOUT = "response_timeout"
    CONNECTION_FAILED = "connection_failed"
    DISCONNECTED = "disconnected"
    SERVICE = "service"
    AUTH = "auth"
    RECOGNITION = "recognition"
    LOCAL_UNAVAILABLE = "local_unavailable"
    GPU_UNAVAILABLE = "gpu_unavailable"
    NO_TEXT = "no_text"


@dataclass(frozen=True)
class SessionStatus:
    phase: ConnectionPhase = ConnectionPhase.IDLE
    phase_since: float = 0.0
    last_response_at: float | None = None
    fault: SessionFault | None = None
