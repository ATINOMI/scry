"""Explicit opt-in benchmark. Always verify the entire 20-byte SRAM window."""
import argparse
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sram", required=True, type=lambda s: int(s, 0))
    parser.add_argument("--confirm-readable", action="store_true")
    parser.add_argument("--speed", type=int, default=1000, help="SWD kHz")
    parser.add_argument("--serial")
    opts = parser.parse_args()
    if not opts.confirm_readable or opts.sram % 4 or not 0x20000000 <= opts.sram <= 0x3fffffec:
        parser.error("confirm an aligned, readable 20-byte Cortex-M SRAM window")
    cmd = [sys.executable, "-m", "scry", "--json", "capture", "--backend", "cmsis-dap",
           "--count", "10000", "--speed", str(opts.speed), "--pipeline", "auto",
           "--burst", "auto", "--metrics"]
    if opts.serial:
        cmd += ["--dap-serial", opts.serial]
    cmd += [f"{opts.sram+i:#x}:u32" for i in range(0, 20, 4)]
    rates = []
    with tempfile.TemporaryDirectory() as folder:
        for run in range(3):
            proc = subprocess.run(cmd + ["--csv", str(Path(folder) / f"{run}.csv")],
                                  capture_output=True, text=True, timeout=120)
            if proc.returncode:
                raise SystemExit(proc.stdout or proc.stderr)
            result = json.loads(proc.stdout)
            if result["samples"] != 10000:
                raise SystemExit("Incomplete capture")
            rates.append(result["hz"])
    print(json.dumps(dict(host_hz=rates, median_hz=statistics.median(rates),
                          swd_khz=opts.speed, bytes_per_frame=20, samples_per_run=10000)))


if __name__ == "__main__":
    main()
