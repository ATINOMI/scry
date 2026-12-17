from backend import ProtocolError, TargetStateError
from capture import OutputError


def classify(exc):
    return next((name for cls, name in (
            (OutputError, "output"), (TargetStateError, "target_state"),
            (ProtocolError, "protocol"), (TimeoutError, "timeout"),
            (OSError, "transport"), (ValueError, "validation"),
            (KeyboardInterrupt, "interrupt")) if isinstance(exc, cls)), "internal")
