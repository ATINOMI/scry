import argparse
from models import Request, default_openocd


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def positive(value):
    number = int(value)
    if number < 1:
        raise ValueError("expected a positive integer")
    return number


def auto_or_positive(value):
    return value if value == "auto" else positive(value)


def parse(argv=None):
    p = Parser(description="Scry live memory sampler", epilog="Interactive console: scry tui --help")
    p.add_argument("action", choices=["probe", "inspect", "read", "capture", "wave"])
    p.add_argument("expressions", nargs="*", help="global.field or 0xADDRESS:u32")
    p.add_argument("--backend", choices=("openocd", "cmsis-dap"), default="openocd")
    p.add_argument("--pipeline", type=auto_or_positive, default=16, metavar="auto|N")
    p.add_argument("--burst", type=auto_or_positive, default=1, metavar="auto|N",
                   help="frames per packet (auto packs a static SRAM block, up to 15)")
    p.add_argument("--banked", action="store_true",
                   help="try verified AHB-AP banked reads for one static SRAM window")
    p.add_argument("--dap-serial")
    for option in ("--dap-vid", "--dap-pid"):
        p.add_argument(option, type=lambda value: int(value, 0))
    p.add_argument("--elf")
    p.add_argument("--csv")
    p.add_argument("--wave")
    p.add_argument("--consistency", choices=("fast", "verify-pointer", "sequence"), default="fast")
    p.add_argument("--sequence-address", type=lambda v: int(v, 0))
    p.add_argument("--metadata", action="store_true")
    p.add_argument("--timestamp", choices=("host", "systick", "timer", "dwt"), default="host")
    p.add_argument("--timer-address", type=lambda x: int(x, 0))
    p.add_argument("--timer-hz", type=positive)
    p.add_argument("--timer-bits", type=positive)
    p.add_argument("--timer-down", action="store_true")
    p.add_argument("--tick-address", type=lambda x: int(x, 0),
                   help="aligned SRAM u32 incremented on each SysTick reload")
    p.add_argument("--metrics", action="store_true")
    p.add_argument("--async-csv", action="store_true")
    p.add_argument("--health-every", type=positive)
    p.add_argument("--overview", type=positive)
    p.add_argument("--count", type=int, default=1000)
    p.add_argument("--merge-gap", type=int, default=0)
    p.add_argument("--retries", type=int, default=0)
    p.add_argument("--port", type=int)
    p.add_argument("--rsp", action="store_true")
    p.add_argument("--live-rsp-confirmed", action="store_true")
    p.add_argument("--start", action="store_true")
    p.add_argument("--openocd", default=default_openocd(), help="OpenOCD executable (OPENOCD_PATH or PATH)")
    p.add_argument("--interface", default="interface/cmsis-dap.cfg")
    p.add_argument("--target", default="target/stm32f4x.cfg")
    p.add_argument("--speed", type=int, default=8000)
    p.add_argument("--json", action="store_true")
    return Request(**vars(p.parse_intermixed_args(argv)))
