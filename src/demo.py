"""Offline, byte-addressable motor telemetry for both user interfaces."""
import math
import struct
import time

CHANNELS = tuple("motor." + name for name in (
    "target_rpm", "speed_rpm", "error_rpm", "current_a",
    "voltage_v", "temperature_c", "duty_pct", "position_deg",
))


class DemoBackend:
    info = {"mode": "demo"}

    def __enter__(self):
        self.start = time.perf_counter()
        return self

    def __exit__(self, *exc):
        pass

    def read(self, address, size):
        t = time.perf_counter() - self.start
        target = 900 + 300 * math.sin(t * 1.6)
        speed = 900 + 285 * math.sin(t * 1.6 - .35) + 8 * math.sin(19*t)
        current = 1.5 + (target - speed) / 100
        data = struct.pack("<8f", target, speed, target - speed, current,
                           24 - .18*current, 38 + 2*math.sin(.4*t),
                           target / 15, (5400*t - 1068.75*math.cos(1.6*t - .35)) % 360)
        offset = address - 0x20000000
        if 0 <= offset < len(data):
            return data[offset:offset+size].ljust(size, b"\0")
        return bytes(size)

