"""Bounded capture output. Only the worker touches the stream after the header."""
import csv
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor


METADATA = ["sample_index", "session_index", "batch_index", "batch_offset", "host_time_ns"]


class OutputError(RuntimeError):
    pass


class Metrics:
    def __init__(self):
        self.packets = self.depth = 0
        self.previous = None
        self.intervals = deque(maxlen=8192)
        self.maximum = 0
        self.target = None

    def observe(self, now):
        if self.previous is not None and now != self.previous:
            dt = (now - self.previous) * 1000
            self.intervals.append(dt)
            self.maximum = max(self.maximum, dt)
        self.previous = now

    def report(self):
        data = sorted(self.intervals) or [0]
        result = dict(host_gap_ms={str(p): data[(len(data)-1)*p//100] for p in (50, 95, 99)},
                    max_gap_ms=self.maximum, packets=self.packets,
                    mean_pending=self.depth / self.packets if self.packets else None)
        if self.target:
            result.update(self.target.report())
        return result


class CsvSink:
    def __init__(self, out, names, metadata, threaded, stats, metrics):
        self.out = out
        self.writer = csv.writer(out)
        self.stats = stats
        self.metrics = metrics
        self.failed = False
        self.seconds = 0
        self.pending = deque()
        self.rows = []
        self.committed = self.reads = self.batch_reads = 0
        self.write([["Time (s)", *names, *(METADATA if metadata else [])]], 0, header=True)
        self.pool = ThreadPoolExecutor(1) if threaded else None

    def write(self, rows, reads, header=False):
        if self.failed:
            return
        start = time.perf_counter()
        try:
            self.writer.writerows(rows)
            self.out.flush()
        except Exception as exc:
            self.failed = True
            raise OutputError(f"CSV write failed: {exc}") from exc
        if not header:
            self.committed += len(rows)
            self.reads += reads
            self.seconds += time.perf_counter() - start

    def add(self, row, reads):
        if self.pool:
            self.rows.append(row)
            self.batch_reads += reads
            if len(self.rows) == 64:
                self.submit()
        else:
            if self.metrics:
                start = time.perf_counter()
            try:
                self.writer.writerow(row)
                if (self.stats["samples"] + 1) % 64 == 0:
                    self.out.flush()
                if self.metrics:
                    self.seconds += time.perf_counter() - start
            except Exception as exc:
                raise OutputError(f"CSV write failed: {exc}") from exc
        self.stats["samples"] += 1
        self.stats["reads"] += reads

    def submit(self):
        if len(self.pending) >= 4:
            self.pending[0].result()
            self.pending.popleft()
        self.pending.append(self.pool.submit(self.write, self.rows, self.batch_reads))
        self.rows, self.batch_reads = [], 0

    def flush(self):
        if self.pool:
            if self.rows:
                self.submit()
            while self.pending:
                self.pending[0].result()
                self.pending.popleft()
        else:
            try:
                self.out.flush()
            except Exception as exc:
                raise OutputError(f"CSV flush failed: {exc}") from exc

    def __enter__(self):
        return self

    def __exit__(self, *args):
        try:
            self.flush()
        finally:
            if self.pool:
                self.pool.shutdown()
                if self.committed != self.stats["samples"]:
                    self.stats.pop("hz", None)
                    if self.stats.get("last_checked_sample", -1) >= self.committed:
                        self.stats.pop("last_checked_sample")
                self.stats.update(samples=self.committed, reads=self.reads)
            if self.metrics:
                self.stats["metrics"] = self.metrics.report()
                self.stats["metrics"]["csv_ms"] = self.seconds * 1000
