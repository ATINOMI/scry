"""Read-only timing samples appended to each native frame, after its payload."""
from collections import deque

from backend import TargetStateError

SYSTICK_LOAD = 0xE000E014
SYSTICK_VAL = 0xE000E018
CYCCNT = 0xE0001004


def validate(args):
    if args.timestamp != "timer" and (args.timer_address is not None or
                                      args.timer_bits is not None or args.timer_down):
        raise ValueError("timer-address/bits/down require --timestamp timer")
    if args.tick_address is not None and (args.timestamp != "systick" or args.tick_address % 4
                                         or not 0x20000000 <= args.tick_address < 0x20100000):
        raise ValueError("tick-address requires systick and aligned SRAM")
    if args.timestamp == "host":
        if args.timer_hz:
            raise ValueError("timer-hz requires a target clock")
        return
    if (args.action != "capture" or args.backend != "cmsis-dap" or args.sequence_address is not None
            or args.retries):
        raise ValueError("target time requires static native capture without sequence or retries")
    if args.timestamp == "timer":
        addr = args.timer_address
        if (not args.timer_hz or addr is None or addr % 4 or not 0 <= addr <= 0xfffffffc
                or addr == 0xE000E010 or not 1 <= (args.timer_bits or 32) <= 32):
            raise ValueError("timer requires safe aligned timer-address, timer-hz and 1..32 bits")


def configure(args, backend):
    def read(address):
        return int.from_bytes(backend.read(address, 4), "little")

    hz = args.timer_hz
    if args.timestamp == "dwt":
        if not (read(0xE000EDFC) & (1 << 24) and read(0xE0001000) & 1):
            raise TargetStateError("DWT CYCCNT disabled (TRCENA/CYCCNTENA); no registers written")
        if not hz:
            raise ValueError("DWT requires --timer-hz in core cycles per second")
        address, period, down = CYCCNT, 1 << 32, False
    elif args.timestamp == "systick":
        # CTRL is read-to-clear. LOAD does not establish the clock frequency.
        period = (read(SYSTICK_LOAD) & 0xffffff) + 1
        if period <= 1:
            raise TargetStateError("invalid SysTick LOAD")
        address, down = SYSTICK_VAL, True
        hz = hz or period * 1000
    else:
        address, period, down = args.timer_address, 1 << (args.timer_bits or 32), args.timer_down
    if len({read(address) % period for _ in range(3)}) == 1:
        raise TargetStateError("counter did not advance during three reads")
    guards = [args.tick_address] if args.tick_address is not None else []
    return TargetClock(hz, period, down, bool(guards)), guards + [address] + guards


def quantiles(samples):
    a = sorted(samples)
    return {str(p): a[(len(a)-1)*p//100] for p in (50, 95, 99)} if a else None


class TargetClock:
    def __init__(self, hz, period, down, guarded):
        self.hz, self.period, self.down, self.guarded = hz, period, down, guarded
        self.last_phase = self.last_tick = self.start = None
        self.drift_ppm = None
        self.elapsed = self.estimates = self.edges = self.zeros = 0
        self.gaps, self.intra, self.inter = (deque(maxlen=8192) for _ in range(3))

    def observe(self, words, now, lane):
        p = self.period
        raw = words[1 if self.guarded else 0] % p
        phase = p - 1 - raw if self.down else raw
        tick = None
        if self.guarded:
            before, _, after = words
            # At a rollover the read on the same side as VAL is the useful one.
            tick = after if phase < p // 2 else before
            if (after - before) % (1 << 32) > 1:
                raise TargetStateError("tick guard advanced more than once")
            self.edges += before != after
        if self.start is None:
            self.start = now
        else:
            delta = phase - self.last_phase
            if self.guarded:
                delta += ((tick - self.last_tick) & 0xffffffff) * p
                if delta < 0 or abs((self.elapsed + delta)/self.hz - (now-self.start)) > 1:
                    raise TargetStateError("inconsistent SysTick epoch or clock rate")
            else:
                delta %= p
                if lane == 0:
                    # Anchor to the whole capture, not the preceding arrival gap.
                    error = (now-self.start)*self.hz - self.elapsed - delta
                    delta += max(0, round(error / p)) * p
                    self.estimates += 1
            self.elapsed += delta
            self.zeros += delta == 0
            gap = delta * 1e6 / self.hz
            self.gaps.append(gap)
            (self.intra if lane else self.inter).append(gap)
        # Compare the same lane of different packets. Transport latency still
        # biases short runs. A host-unwrapped short timer is not independent.
        if not lane and now - self.start >= 1 and (self.guarded or p >= self.hz):
            self.drift_ppm = (self.elapsed / self.hz / (now - self.start) - 1) * 1e6
        self.last_phase, self.last_tick = phase, tick
        return self.elapsed / self.hz

    def report(self):
        return dict(target_gap_us=quantiles(self.gaps), intra_burst_gap_us=quantiles(self.intra),
                    inter_burst_gap_us=quantiles(self.inter), zero_gaps=self.zeros,
                    host_assisted_boundaries=self.estimates, tick_edges=self.edges,
                    clock_drift_ppm=self.drift_ppm)
