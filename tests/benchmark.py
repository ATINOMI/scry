"""Offline paired benchmark. Pass a baseline src directory for comparisons."""
from pathlib import Path
from statistics import median
from time import perf_counter
import importlib.util
import sys

from test_cli import MockDAP


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def measure(path, burst):
    sampler = load(path, "sampler")
    native = load(path, "cmsis_dap")
    channel = sampler.Channel("x", "unsigned", 4, (0x20001000,))
    plan = sampler.Sampler([channel], 0)
    count = 16384
    with native.CMSISDAP(MockDAP(), burst=burst) as dap:
        start = perf_counter()
        total = sum(v[0] for v, _, _ in plan.frames(dap, count, perf_counter, True))
        elapsed = perf_counter() - start
    assert total == count * (count + 1) // 2
    return count / elapsed


if __name__ == "__main__":
    paths = [Path(p) for p in sys.argv[1:]] + [Path(__file__).resolve().parents[1] / "src"]
    for burst in (1, 8):
        rates = {p: [] for p in paths}
        for n in range(7):
            for path in paths[::1 if n % 2 else -1]:
                rates[path].append(measure(path, burst))
        for path in paths:
            print(path, "burst", burst, "median frames/s", round(median(rates[path])))
