from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
import re
import time

from backend import connect, server
from capture import CsvSink, OutputError, Metrics
from sampler import Channel, Sampler
from symbols import Firmware, live_plan
from waveform import render
import target_clock


def firmware(path):
    from io import BytesIO
    from elftools.common.exceptions import ELFError
    try:
        fw = Firmware(BytesIO(Path(path).read_bytes()))
        if not fw.elf.little_endian or fw.elf.elfclass != 32:
            raise ValueError("expected 32-bit little-endian ELF")
        fw.index()
        return fw
    except (OSError, ELFError) as exc:
        raise ValueError(f"Invalid ELF {path}: {exc}") from exc


def channels(args, fw=None):
    if args.elf:
        fw = fw or firmware(args.elf)
        if args.action == "inspect":
            return [fw.inspect(expr) for expr in args.expressions]
        return [Channel(expr, *live_plan(fw, expr)) for expr in args.expressions]
    if args.action == "inspect":
        raise ValueError("inspect requires --elf")
    result = []
    for expr in args.expressions:
        m = re.fullmatch(r"(0[xX][0-9a-fA-F]{1,8}):([ui](?:8|16|32|64)|f32|f64)", expr)
        if not m:
            raise ValueError("expected 0xADDRESS:u32 or supply --elf")
        addr, typ = m.groups()
        kind = {"u": "unsigned", "i": "signed", "f": "float"}[typ[0]]
        result.append(Channel(expr, kind, int(typ[1:]) // 8, (int(addr, 16),)))
    return result


def make_sampler(args, plan):
    return Sampler(plan, args.merge_gap, getattr(args, "consistency", "fast") == "verify-pointer",
                   getattr(args, "sequence_address", None))


def record(args, plan, out, stats, session=None):
    opts = vars(args)
    metadata = opts.get("metadata")
    interval = opts.get("health_every")
    metrics = Metrics() if opts.get("metrics") else None
    sampler = make_sampler(args, plan)
    started = time.perf_counter()
    first = None
    retry = False
    endpoint_context = nullcontext() if session else server(args)
    timed = opts.get("timestamp", "host") != "host"
    names = list(args.expressions)
    if timed:
        names.extend(["tick_before", "counter_raw", "tick_after"] if args.tick_address is not None
                     else ["counter_raw"])
    csv = CsvSink(out, names, metadata, opts.get("async_csv"), stats, metrics)
    with csv as sink, endpoint_context as endpoint:
        while stats["samples"] < args.count:
            if retry:
                stats["reconnects"] += 1
            stage = "connect"
            try:
                with (nullcontext(session.backend) if session else connect(args, endpoint)) as backend:
                    stage = "receive"
                    native = args.backend == "cmsis-dap"
                    if timed:
                        clock, addresses = target_clock.configure(args, backend)
                        sampler.append_counters(addresses)
                        backend.counter_reads = len(addresses)
                        stats.update(timestamp=args.timestamp, timer_hz=clock.hz,
                                     counter_period=clock.period, tick_guard=clock.guarded,
                                     wrap_method="tick_guard" if clock.guarded else "host_estimate",
                                     assumed_1ms=args.timestamp == "systick" and not args.timer_hz)
                        if metrics:
                            metrics.target = clock
                    if metrics and native:
                        backend.metrics = metrics
                    session_start = stats["samples"]
                    try:
                        while stats["samples"] < args.count:
                            remaining = args.count - stats["samples"]
                            n = min(remaining, interval) if interval else remaining
                            with closing(sampler.frames(backend, n, time.perf_counter)) as frames:
                                for values, reads, now in frames:
                                    if session and session.cancel.is_set():
                                        raise InterruptedError("Capture cancelled")
                                    if first is None:
                                        first = now
                                        stats["startup_ms"] = (first - started) * 1000
                                    stamp = now - first
                                    if metadata or timed:
                                        index = stats["samples"]
                                        width = backend.info["burst"] if args.burst == "auto" else args.burst
                                        batch, lane = divmod(index - session_start, width)
                                    if timed:
                                        stamp = clock.observe(values[-len(addresses):], now, lane)
                                    if metadata:
                                        values.extend((index, stats["reconnects"], batch, lane, round(now * 1e9)))
                                    if metrics:
                                        metrics.observe(now)
                                    sink.add([stamp, *values], reads)
                            if interval:
                                stats["last_checked_sample"] = stats["samples"] - 1
                    finally:
                        if native:
                            stats.update(backend.info)
                    stage = "disconnect"
            except OSError as exc:
                sink.flush()
                if session or stage == "disconnect" or stats["reconnects"] >= args.retries:
                    stats["stage"] = stage
                    raise
                retry = True
                time.sleep(.05)
        stats["hz"] = (stats["samples"] - 1) / stamp if stamp > 0 else 0.0
        if timed:
            stats["host_hz"] = (stats["samples"] - 1) / (now - first) if now > first else 0.0


@contextmanager
def read_connection(args, session):
    if session:
        yield session.backend
    else:
        with server(args) as endpoint, connect(args, endpoint) as backend:
            yield backend


def run(args, stats, session=None, fw=None):
    target_clock.validate(args)
    if (args.metadata or args.metrics or args.async_csv) and args.action != "capture":
        raise ValueError("metadata, metrics and async-csv require capture")
    if args.overview and (args.action not in ("capture", "wave") or not args.wave):
        raise ValueError("overview requires waveform output")
    if args.consistency != "fast" and args.action not in ("read", "capture"):
        raise ValueError("consistency requires read or capture")
    if args.health_every and (args.action != "capture" or args.backend != "cmsis-dap"
                              or args.burst == "auto" or args.health_every % args.burst):
        raise ValueError("health-every requires native capture and a multiple of an explicit burst")
    if (args.consistency == "sequence") != (args.sequence_address is not None):
        raise ValueError("sequence requires --sequence-address")
    if args.sequence_address is not None and (args.burst != 1 or args.banked or args.sequence_address % 4
                                               or not 0 <= args.sequence_address <= 0xfffffffc):
        raise ValueError("sequence requires aligned u32 and burst 1 without banked reads")
    if (args.burst != 1 or args.banked) and (args.backend != "cmsis-dap" or args.action != "capture"):
        raise ValueError("burst and banked reads require capture --backend cmsis-dap")
    if args.backend == "cmsis-dap" or args.action == "probe":
        if args.start or args.rsp or args.port is not None or args.live_rsp_confirmed:
            raise ValueError("OpenOCD session options incompatible with cmsis-dap")
        if not 1 <= args.speed <= 4294967:
            raise ValueError("invalid SWD speed or pipeline")
        if any(x is not None and not 0 <= x <= 65535 for x in (args.dap_vid, args.dap_pid)):
            raise ValueError("invalid VID/PID")
    if args.action == "probe":
        if args.expressions:
            raise ValueError("probe accepts no channels")
        from cmsis_dap import WindowsHID, probe_info
        return probe_info(WindowsHID(args.dap_serial, args.dap_vid, args.dap_pid, flush=False))
    if args.action == "wave":
        return render(args.csv, args.wave, allow_single=True, overview=args.overview)
    if not args.expressions or len(set(args.expressions)) != len(args.expressions):
        raise ValueError("provide unique channels")
    plan = channels(args, fw)
    if args.timestamp != "host" and any(len(ch.steps) != 1 for ch in plan):
        raise ValueError("target time requires static addresses")
    if args.action == "inspect":
        return {"symbols": plan}
    if args.health_every and not any(ch.width for ch in plan):
        raise ValueError("health checks require memory reads")
    if args.count < 1 or min(args.merge_gap, args.retries) < 0:
        raise ValueError("invalid sampling limits")
    if args.port is not None and not 1 <= args.port <= 65535:
        raise ValueError("invalid port")
    if (args.burst != 1 or args.banked) and any(len(ch.steps) != 1 for ch in plan):
        raise ValueError("burst and banked reads do not support dynamic pointers")
    if args.action == "read":
        with read_connection(args, session) as backend:
            values, reads = make_sampler(args, plan).sample(backend)
            if args.backend == "cmsis-dap":
                stats.update(backend.info)
            return {"values": dict(zip(args.expressions, values)), "reads": reads}
    if not args.csv or Path(args.csv).suffix.lower() != ".csv":
        raise ValueError("capture requires --csv FILE.csv")
    if args.wave and (Path(args.wave).exists() or Path(args.wave).suffix.lower() != ".html"):
        raise ValueError("provide a new HTML path")
    try:
        out = open(args.csv, "x", newline="", encoding="utf8")
    except OSError as exc:
        raise OutputError(str(exc)) from exc
    try:
        stats.update(samples=0, reads=0, reconnects=0, csv=args.csv)
        record(args, plan, out, stats, session)
    finally:
        try:
            out.close()
        except OSError as exc:
            raise OutputError(str(exc)) from exc
    return {}
