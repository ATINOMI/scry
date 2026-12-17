import os
from dataclasses import dataclass, field
from typing import Optional, Union


def default_openocd():
    return os.getenv("OPENOCD_PATH") or "openocd"


@dataclass(frozen=True)
class Request:
    action: str
    expressions: tuple = ()
    burst: Union[int, str] = 1
    dap_serial: Optional[str] = None
    dap_vid: Optional[int] = None
    dap_pid: Optional[int] = None
    elf: Optional[str] = None
    csv: Optional[str] = None
    wave: Optional[str] = None
    consistency: str = 'fast'
    sequence_address: Optional[int] = None
    metadata: bool = False
    metrics: bool = False
    async_csv: bool = False
    health_every: Optional[int] = None
    overview: Optional[int] = None
    count: int = 1000
    merge_gap: int = 0
    retries: int = 0
    port: Optional[int] = None
    rsp: bool = False
    live_rsp_confirmed: bool = False
    start: bool = False
    openocd: str = field(default_factory=default_openocd)
    interface: str = 'interface/cmsis-dap.cfg'
    target: str = 'target/stm32f4x.cfg'
    speed: int = 8000
    json: bool = False
    backend: str = 'openocd'
    pipeline: Union[int, str] = 16
    banked: bool = False
    timestamp: str = "host"
    timer_address: Optional[int] = None
    timer_hz: Optional[int] = None
    timer_bits: Optional[int] = None
    timer_down: bool = False
    tick_address: Optional[int] = None

    def __post_init__(self):
        object.__setattr__(self, "expressions", tuple(self.expressions))
