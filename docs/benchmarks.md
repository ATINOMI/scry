# Hardware benchmarks

**v0.1.0 · Pending hardware validation.** Demo data and mocks do not measure probe throughput.

With Scry installed, close other probe clients and verify a contiguous 20-byte SRAM window on the running target. The example address is illustrative. Never use peripheral registers. Debug bus traffic can disturb timing.

```powershell
python examples/benchmark_hardware.py --sram 0x20000000 --speed 1000 --confirm-readable
```

The script requires Windows and CMSIS-DAP v1 HID. It reads five aligned words with automatic burst and pipeline settings. Each of three independent captures records 10,000 frames. CSV files live in a temporary directory. The JSON reports individual host receipt rates and their median. These rates include host scheduling and transfer jitter. They cannot establish target-side sampling regularity.

When publishing results, record MCU, clock, probe model and firmware, wired or wireless link, SWD speed, Windows and Python versions, commit and the JSON output. Remove serial numbers and local paths.
