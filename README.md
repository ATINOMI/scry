<p align="center"><img src="assets/medieval_crystal_ball.png" alt="Scry" width="132"></p>

# Scry

See inside your firmware.

[简体中文](README.zh-CN.md) · [Detailed reference (中文)](docs/guide.zh-CN.md)

Inspect variables on a running 32-bit little-endian Cortex-M from Windows. Scry resolves C expressions from ELF/DWARF, reads memory over OpenOCD or native CMSIS-DAP v1 HID, and records CSV and offline HTML waveforms. No firmware logging code is required.

## Install and run

Windows · Python 3.9+ · [Releases](https://github.com/ATINOMI/scry/releases) · [Benchmarks](docs/benchmarks.md)

```powershell
python -m pip install https://github.com/ATINOMI/scry/releases/download/v0.1.0/scry_mcu-0.1.0-py3-none-any.whl
scry demo
```

The demo opens eight synthetic motor signals at 10 Hz. It uses a bundled ELF and a simulated memory backend. No compiler, probe or board required. Press **W** to pause, **C** to record, **T** to change theme or **Q** to exit.

![Scry Textual workbench with simulated motor data](assets/demo.gif)

Run `scry` to pick your own ELF, or `scry inspect --elf firmware.elf 'state.values[1]'` for offline inspection. The Textual workbench opens directly.

## From source

Use `python -m pip install .` from the checkout for the same command. For a pip-free CLI and basic TUI, run `python -B build.py` followed by `python build/scry.pyz --help`. To build distribution artifacts, install the build package and run `python -I -m build`. The isolated interpreter avoids the local build.py name collision.

The bundled fixture is built from [motor.c](examples/motor.c). To regenerate it from PowerShell with Arm GNU Toolchain on PATH:

```powershell
arm-none-eabi-gcc -g -gdwarf-4 "-fdebug-prefix-map=$PWD=." -mcpu=cortex-m4 -nostdlib '-Wl,-e,motor' '-Wl,-Tdata=0x20000000' examples/motor.c -o scry/motor.elf
```

## Connect a target

Check the firmware build, readable RAM range and probe configuration first. The CLI defaults to an existing OpenOCD Tcl server. For example, with an STM32F407 and verified SRAM:

```powershell
scry read --port 6666 0x20000000:u32
scry capture --port 6666 --count 1000 --csv run.csv --wave run.html 0x20000000:u32
```

Use fresh output names. For managed OpenOCD, replace --port 6666 with --start. Executable precedence is --openocd, OPENOCD_PATH, then PATH. Defaults assume CMSIS-DAP over SWD and STM32F4. For native HID, close other probe clients and use --backend cmsis-dap instead of --port. Textual defaults to native HID.

Scry does not request a halt or reset. Debug scripts can change target state, peripheral reads can have side effects, and multiple reads are not atomic. Bus traffic and host scheduling affect timing. See the [reference](docs/guide.zh-CN.md) for timestamps, metrics, RSP precautions and the offline-by-default MCP bridge.

## Test and license

After building and installing the optional dependencies and Arm compiler, run `python -B -m unittest discover -s tests`. Tests use local fixtures, mock probes and loopback sockets. Hardware compatibility requires separate verification.

[Apache-2.0](LICENSE) · [Third-party notices](THIRD_PARTY.md)
