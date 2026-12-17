from dataclasses import dataclass
import math


@dataclass
class State:
    firmware: str = "EMPTY"
    session: str = "OFFLINE"
    activity: str = "IDLE"

    def transition(self, event):
        if event == "error":
            self.session, self.activity = "ERROR", "IDLE"
        elif event == "stop":
            self.activity = "IDLE"
        elif event == "done" and self.activity == "CAPTURING":
            self.activity = "RESULT"
        elif self.firmware == "READY" and self.activity != "CAPTURING" and event in ("watch", "capture"):
            self.activity = "WATCHING" if event == "watch" else "CAPTURING"
        else:
            raise ValueError("Operation unavailable")


def spark(values, full):
    levels = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588" if full else ".:-=+*#@"
    valid = [v for v in values if v is not None and math.isfinite(v)]
    if not valid:
        return "-"
    low, high = min(valid), max(valid)
    scale = max(abs(low), abs(high), 1) if not math.isfinite(high-low) else 1
    def level(v):
        fraction = (v/scale - low/scale) / ((high/scale - low/scale) or 1)
        return levels[min(7, int(7 * fraction))]
    return "".join(level(v)
                   if v is not None and math.isfinite(v) else " " for v in values)
