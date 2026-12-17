"""CMSIS-DAP v1 SWD, single owner of AP0. Transport packets omit report ID."""
import ctypes as c
import struct
import sys
import time
from collections import deque
from typing import Protocol

from backend import read_spec, ProtocolError, TargetStateError


class IHidTransport(Protocol):
    capacity: int

    def submit(self, packet: bytes): ...
    def recv(self, timeout: float) -> bytes: ...
    def close(self): ...


def word(value):
    return struct.pack("<I", value)


def transfer(reply, count, reads):
    if len(reply) < 3 + 4 * reads or reply[:3] != bytes((5, count, 1)):
        raise ProtocolError(f"DAP transfer failed (expected {count}, header {reply[:3].hex()})")
    return memoryview(reply)[3:3 + 4 * reads]


def probe_info(io):
    """Own the transport for info queries only, without entering a SWD session."""
    def query(key):
        io.submit(bytes((0, key)))
        data = io.recv(2.0)
        if len(data) < 2 or data[0] or data[1] > len(data) - 2:
            raise ProtocolError(f"invalid DAP_Info response for {key:#04x}")
        return data[2:2 + data[1]]

    try:
        info = dict(backend="cmsis-dap", hid_rx=io.rx, hid_tx=io.tx)
        for key, name in zip((1, 2, 3, 4, 9),
                             ("vendor", "product", "serial", "protocol_version", "fw_version")):
            info[name] = query(key).rstrip(bytes(1)).decode("utf8", "replace") or None
        mask = int.from_bytes(query(0xf0), "little")
        flags = ("swd", "jtag", "swo_uart", "swo_manchester", "atomic",
                 "timestamp", "swo_streaming")
        info["capabilities_mask"] = mask
        info["capabilities"] = {name: bool(mask & (1 << i)) for i, name in enumerate(flags)}
        for key, name, width in ((0xf1, "timestamp_clock", 4), (0xfd, "swo_buffer_size", 4),
                                 (0xfe, "packet_count", 1), (0xff, "packet_size", 2)):
            raw = query(key)
            if raw and len(raw) != width:
                raise ProtocolError(f"invalid DAP_Info width for {name}")
            info[name] = int.from_bytes(raw, "little") if raw else None
        return info
    finally:
        io.close()


# Write only DP ABORT, CTRL/STAT, SELECT and AP CSW, TAR. Never write DRW.
CSW32 = b"\x01" + word(0x23000012)
CSW8 = b"\x01" + word(0x23000010)


def compile_frame(requests, size):
    """A frame starts and ends in word mode. Reissue TAR for each burst."""
    packets, slices = [], []
    body = bytearray()
    count = reads = offset = 0
    mode = CSW32

    def flush():
        nonlocal reads, count
        if count:
            packets.append((bytes((5, 0, count)) + body, count, reads))
            body.clear()
            reads = count = 0

    def add_write(op):
        nonlocal count
        if len(body) + 8 > size or count == 255:
            flush()
        body.extend(op)
        count += 1

    for address, length in requests:
        _, unit, total, skip, _ = read_spec(address, length)
        base = address - skip
        if unit == 1 and 0x20000000 <= address and address + length <= 0x20100000:
            # Widen even when padding pushes the physical read over 1024.
            base = address & ~3
            skip = address - base
            total = (length + skip + 3) & ~3
            unit = 4
        desired = CSW32 if unit == 4 else CSW8
        if mode != desired:
            add_write(desired)
            mode = desired
        start = offset + (skip if unit == 4 else base % 4)
        if unit == 4:
            slices.append((slice(start, start + length),))
        else:
            # Each byte access returns a word with data in TAR[1:0]'s lane.
            slices.append(tuple(slice(offset + i*4 + (base+i)%4,
                                      offset + i*4 + (base+i)%4 + 1)
                                for i in range(length)))
        while total:
            n = min(total // unit, (1024 - base % 1024) // unit,
                    size - 8 - len(body), (size - 3)//4 - reads, 254 - count)
            if n <= 0:
                flush()
                continue
            add_write(b"\x05" + word(base))
            body.extend(b"\x0f" * n)
            count += n
            reads += n
            offset += n * 4
            base += n * unit
            total -= n * unit
    if mode != CSW32:
        add_write(CSW32)
    flush()
    return packets, slices


def repeat_packet(packet, copies, size):
    data, ops, reads = packet
    if (ops * copies > 255 or 3 + (len(data)-3) * copies > size
            or 3 + 4 * reads * copies > size):
        raise ValueError("burst exceeds DAP_Transfer capacity")
    return bytes((5, 0, ops * copies)) + data[3:] * copies, ops * copies, reads * copies


def single_sram(requests, packets):
    if len(requests) != 1 or len(packets) != 1:
        return False
    address, length = requests[0]
    return 0x20000000 <= address and address + length <= 0x20100000


def auto_burst(packet, size):
    # Bound latency at the largest burst exercised on the 256-byte probe.
    data, ops, reads = packet
    return min(15, (size - 3) // (len(data) - 3), (size - 3) // (4 * reads),
               255 // ops)


def extract(frame, slices):
    return [frame[spans[0]] if len(spans) == 1 else b"".join(frame[s] for s in spans)
            for spans in slices]


class CMSISDAP:
    def __init__(self, transport: IHidTransport, speed=8000, pipeline=16, burst=1, *, banked=False):
        self.io = transport
        self.speed = speed
        self.auto = pipeline == "auto"
        self.pipeline = 16 if self.auto else pipeline
        self.burst = burst
        self.banked = banked
        self.bank_selected = False
        self.pending = 0
        self.connected = False

    def _send(self, packet):
        try:
            self.io.submit(packet)
            self.pending += 1
        except BaseException:
            # Drain complete pairs even if interrupted just after submit.
            if getattr(self.io, "partial", False):
                self.connected = False
            self.pending = getattr(self.io, "outstanding", self.pending)
            raise

    def _receive(self):
        try:
            reply = self.io.recv(2.0)
            self.pending -= 1
        except BaseException:
            # A signal can land after an overlapped pair was dequeued.
            self.pending = getattr(self.io, "outstanding", self.pending)
            if getattr(self.io, "partial", False):
                self.connected = False
            raise
        return reply

    def _command(self, packet, expected=0):
        self._send(packet)
        reply = self._receive()
        if reply[:2] != bytes((packet[0], expected)):
            raise ProtocolError(f"DAP command {packet[0]:02x} failed: {reply[:3].hex()}")
        return reply[2:]

    def _reg(self, op, value=None):
        body = bytes((5, 0, 1, op))
        self._send(body if value is None else body + word(value))
        return int.from_bytes(transfer(self._receive(), 1, int(value is None)), "little")

    def __enter__(self):
        try:
            count = int.from_bytes(self._command(b"\x00\xfe", 1)[:1], "little")
            size = int.from_bytes(self._command(b"\x00\xff", 2)[:2], "little")
            if (not count or not 21 <= size <= self.io.capacity or self.pipeline < 1
                    or (self.burst != "auto" and self.burst < 1)):
                raise ValueError("invalid DAP packet geometry or pipeline")
            self.pipeline = min(count, self.pipeline)
            if hasattr(self.io, "reserve"):
                self.io.reserve(self.pipeline)
            self.info = dict(backend="cmsis-dap", pipeline=self.pipeline,
                             packet_count=count, packet_size=size)
            self._command(b"\x02\x01", 1)
            self.connected = True
            self._command(b"\x11" + word(self.speed * 1000))
            self._command(b"\x04\x00\x64\x00\x00\x00")
            self._command(b"\x13\x00")
            for attempt in range(2):
                try:
                    self._attach()
                    break
                except ValueError:
                    # Only replay completed protocol transactions, never pending I/O.
                    if attempt or self.pending or not self.connected:
                        raise
                    time.sleep(.01)
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def _attach(self):
        self._command(b"\x12\x98" + b"\xff"*8 + b"\x9e\xe7" + b"\xff"*8 + b"\x00")
        if self._reg(2) in (0, 0xffffffff):
            raise ProtocolError("invalid DPIDR")
        self._reg(0, 0x1e)
        self._reg(8, 0)
        self._reg(4, 0x50000000)
        deadline = time.monotonic() + 2
        while not self._powered(self._reg(6)):
            if time.monotonic() >= deadline:
                raise TimeoutError("SWD power-up timeout")
        self._reg(8, 0xf0)
        idr = self._reg(15)
        self._reg(8, 0)
        # ADIv5 APIDR.CLASS = MEM-AP, TYPE = AHB-AP.
        if idr & 0x1e00f != 0x10001:
            raise ProtocolError(f"invalid AP0 AHB-AP IDR 0x{idr:08x}")
        self._reg(1, 0x23000012)
        self._check_state()

    @staticmethod
    def _powered(status):
        if status & 0xb2:
            raise TargetStateError(f"sticky error in DP CTRL/STAT 0x{status:08x}")
        return status & 0xa0000000 == 0xa0000000

    def _check_state(self):
        # DeviceEn is read-only. Verify it alongside AddrInc=single, Size=word.
        csw = self._reg(3)
        status = self._reg(6)
        if not self._powered(status):
            raise TargetStateError(f"power lost in DP CTRL/STAT 0x{status:08x}")
        if csw & 0x77 != 0x52:
            raise TargetStateError(f"invalid AP0 CSW 0x{csw:08x} (DeviceEn/AddrInc/Size)")

    def _drain(self):
        while self.pending:
            self._receive()

    def _restore_bank(self):
        if self.bank_selected:
            self._reg(8, 0)
            self.bank_selected = False

    def _verify_banked(self, address, original):
        # BD0..3 share the same AP register offsets as CSW/TAR/.../DRW.
        # Only DP SELECT and AP reads are allowed while bank 1 is selected.
        data, ops, reads = original
        self._send(data)
        reference = bytes(transfer(self._receive(), ops, reads))
        self._reg(5, address)
        packet = bytes((5, 0, reads)) + bytes(3 + 4*i for i in range(reads))
        self.bank_selected = True
        try:
            self._reg(8, 0x10)
            self._send(packet)
            actual = transfer(self._receive(), reads, reads)
        except ProtocolError:
            if self.pending:
                raise
            reason = "transfer"
        else:
            if actual == reference:
                self.info["banked"] = True
                return packet, reads, reads
            reason = "mismatch"
        # A changing window can also fail comparison. Never publish trial data.
        self._restore_bank()
        self._check_state()
        self.info["banked_fallback"] = reason
        return original

    def __exit__(self, typ, exc, tb):
        try:
            self._drain()
            if self.connected:
                self._restore_bank()
                self._command(b"\x03")
        except Exception:
            if typ is None:
                raise
        finally:
            self.io.close()

    def stream_frames(self, requests, count):
        if self.bank_selected:
            raise ProtocolError("banked stream still active or AP bank not restored")
        size = self.info["packet_size"]
        packets, slices = compile_frame(requests, size)
        burst = self.burst
        original = packets[0] if packets else None
        eligible = single_sram(requests, packets)
        if burst == "auto":
            timed = getattr(self, "counter_reads", 0)
            timed_sram = timed and single_sram(requests[:-timed], packets)
            burst = auto_burst(original, size) if eligible or timed_sram else 1
            self.info["burst"] = burst
        if burst > 1:
            if len(packets) != 1:
                raise ValueError("burst requires a single DAP_Transfer packet")
            packets = [repeat_packet(original, burst, size)]
            self.info["burst"] = burst
        if self.auto:
            compact = len(requests) == len(packets) == 1 and packets[0][2] * 4 <= 32
            self.pipeline = min(self.info["packet_count"], 16 if compact else 4)
            self.info["pipeline"] = self.pipeline
        try_banked = self.banked and eligible and requests[0][0] % 16 == 0 and original[2] <= 4
        if self.banked:
            self.info["banked"] = False
            self.info.pop("banked_fallback", None)
            if not try_banked:
                self.info["banked_fallback"] = "layout"
        if not packets:
            for _ in range(count):
                yield [], time.perf_counter()
            return
        width = len(packets)
        batches, tail = divmod(count, burst)
        total = width * (batches + bool(tail))
        metrics = getattr(self, "metrics", None)
        sent = 0
        frame = bytearray()
        try:
            if try_banked and count:
                original = self._verify_banked(requests[0][0], original)
                packets = [repeat_packet(original, burst, size)]
            # Shorten the last request too. Extra reads can have side effects.
            last = repeat_packet(original, tail, size) if tail else packets[-1]
            for i in range(total):
                while sent < total and self.pending < self.pipeline:
                    packet = last if sent == total - 1 else packets[sent % width]
                    self._send(packet[0])
                    sent += 1
                if metrics:
                    metrics.packets += 1
                    metrics.depth += self.pending
                final = i == total - 1
                _, ops, reads = last if final else packets[i % width]
                data = transfer(self._receive(), ops, reads)
                if width > 1:
                    frame.extend(data)
                    if (i + 1) % width:
                        continue
                    data = memoryview(frame).toreadonly()
                    frame = bytearray()
                now = time.perf_counter()
                if final:
                    self._restore_bank()
                    self._check_state()
                if burst == 1:
                    yield extract(data, slices), now
                else:
                    stride = original[2] * 4
                    for start in range(0, len(data), stride):
                        yield extract(data[start:start + stride], slices), now
        finally:
            self._drain()
            if self.connected:
                self._restore_bank()

    def read_blocks(self, requests):
        (result, _), = self.stream_frames(requests, 1)
        return [bytes(block) for block in result]

    def read(self, address, size):
        return self.read_blocks([(address, size)])[0]


# Windows ABI. All DLL loading is lazy so importing and testing is hardware-free.
D, H, U = c.c_uint32, c.c_void_p, c.c_uint16


class Interface(c.Structure):
    _fields_ = [("size", D), ("guid", c.c_byte * 16), ("flags", D), ("reserved", H)]


class Attributes(c.Structure):
    _fields_ = [("size", D), ("vid", U), ("pid", U), ("version", U)]


class Overlapped(c.Structure):
    _fields_ = [("internal", H), ("high", H), ("offset", D), ("upper", D), ("event", H)]


def bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn


INVALID = H(-1).value


class WindowsHID:
    def __init__(self, serial=None, vid=None, pid=None, *, flush=True):
        if sys.platform != "win32":
            raise OSError("native CMSIS-DAP HID requires Windows")
        k, s, h = [c.WinDLL(name, use_last_error=True)
                   for name in ("kernel32", "setupapi", "hid")]
        self.open = bind(k, "CreateFileW", H, c.c_wchar_p, D, D, H, D, D, H)
        self.release = bind(k, "CloseHandle", D, H)
        self.event = bind(k, "CreateEventW", H, H, D, D, H)
        self.reset = bind(k, "ResetEvent", D, H)
        self.write = bind(k, "WriteFile", D, H, H, D, H, H)
        self.read = bind(k, "ReadFile", D, H, H, D, H, H)
        self.wait = bind(k, "WaitForSingleObject", D, H, D)
        self.result = bind(k, "GetOverlappedResult", D, H, H, H, D)
        self.cancel = bind(k, "CancelIoEx", D, H, H)
        self.queue = deque()
        self.partial = False
        guid = (c.c_byte * 16)()
        bind(h, "HidD_GetHidGuid", None, H)(guid)
        devices = bind(s, "SetupDiGetClassDevsW", H, H, H, H, D)(guid, None, None, 18)
        if devices == INVALID:
            raise c.WinError(c.get_last_error())
        matches = []
        try:
            enum = bind(s, "SetupDiEnumDeviceInterfaces", D, H, H, H, D, H)
            detail = bind(s, "SetupDiGetDeviceInterfaceDetailW", D, H, H, H, D, H, H)
            item = Interface(c.sizeof(Interface))
            index = 0
            while enum(devices, None, guid, index, c.byref(item)):
                index += 1
                n = D()
                detail(devices, c.byref(item), None, 0, c.byref(n), None)
                if n.value < 6:
                    continue
                buf = c.create_string_buffer(n.value)
                D.from_buffer(buf).value = 8 if c.sizeof(H) == 8 else 6
                if not detail(devices, c.byref(item), buf, n, None, None):
                    continue
                path = c.wstring_at(c.addressof(buf) + 4)
                dev = self.open(path, 0, 3, None, 3, 0, None)
                if dev == INVALID:
                    continue
                try:
                    attr = Attributes(c.sizeof(Attributes))
                    if not bind(h, "HidD_GetAttributes", c.c_ubyte, H, H)(dev, c.byref(attr)):
                        continue
                    if vid not in (None, attr.vid) or pid not in (None, attr.pid):
                        continue
                    def string(name):
                        data = c.create_unicode_buffer(126)
                        if bind(h, name, c.c_ubyte, H, H, D)(dev, data, c.sizeof(data)):
                            return data.value
                        return ""
                    if "cmsis-dap" not in string("HidD_GetProductString").lower():
                        continue
                    if serial is not None and serial != string("HidD_GetSerialNumberString"):
                        continue
                    pp = H()
                    if not bind(h, "HidD_GetPreparsedData", c.c_ubyte, H, H)(dev, c.byref(pp)):
                        continue
                    try:
                        caps = (U * 32)()  # HIDP_CAPS, first fields Usage, Page, Input, Output
                        if bind(h, "HidP_GetCaps", D, H, H)(pp, caps) == 0x110000:
                            if min(caps[2], caps[3]) >= 22:
                                matches.append((path, caps[2], caps[3]))
                    finally:
                        bind(h, "HidD_FreePreparsedData", c.c_ubyte, H)(pp)
                finally:
                    self.release(dev)
            if c.get_last_error() != 259:
                raise c.WinError(c.get_last_error())
        finally:
            bind(s, "SetupDiDestroyDeviceInfoList", D, H)(devices)
        if len(matches) != 1:
            raise ValueError(f"expected one CMSIS-DAP HID, found {len(matches)}; check selectors")
        path, self.rx, self.tx = matches[0]
        self.capacity = min(self.rx, self.tx) - 1
        self._open_path(h, path, flush)
        self.pool = []
        self.free = deque()
        try:
            self.reserve(1)
        except BaseException:
            self.close()
            raise

    def _open_path(self, hid, path, flush=True):
        self.handle = self.open(path, 0xc0000000, 0, None, 3, 0x40000000, None)
        if self.handle == INVALID:
            raise c.WinError(c.get_last_error())

        if not flush:
            return
        # Best effort before the first request. Some HID stacks lack this API.
        try:
            bind(hid, "HidD_FlushQueue", c.c_ubyte, H)(self.handle)
        except (AttributeError, OSError):
            pass

    def reserve(self, depth):
        """Allocate before streaming. Keep even partially built pairs owned."""
        while len(self.pool) < depth:
            pair = []
            self.pool.append(pair)
            for size in (self.tx, self.rx):
                ov = Overlapped()
                pair.append((ov, c.create_string_buffer(size)))
                ov.event = self.event(None, 1, 0, None)
                if not ov.event:
                    raise c.WinError(c.get_last_error())
            self.free.append(pair)

    def submit(self, packet):
        if len(packet) > self.capacity or not self.free or self.handle is None:
            raise ValueError("invalid HID packet or no available slot")
        pair = self.free.popleft()
        self.partial = True
        try:
            tx = pair[0][1]
            c.memset(tx, 0, self.tx)
            c.memmove(c.addressof(tx) + 1, packet, len(packet))
            for ov, buf in pair:
                if not self.reset(ov.event):
                    raise c.WinError(c.get_last_error())
                ov.internal = ov.high = None
                ov.offset = ov.upper = 0
            self.queue.append(pair)
            for fn, (ov, buf) in zip((self.write, self.read), pair):
                if not fn(self.handle, buf, len(buf), None, c.byref(ov)):
                    if c.get_last_error() != 997:
                        raise c.WinError(c.get_last_error())
            self.partial = False
        except BaseException:
            self.close()
            raise

    @property
    def outstanding(self):
        return len(self.queue)

    def recv(self, timeout):
        pair = self.queue[0]
        try:
            n = D()
            for ov, buf in pair:
                status = self.wait(ov.event, int(timeout*1000))
                if status == 258:
                    raise TimeoutError("CMSIS-DAP HID timeout")
                if status or not self.result(self.handle, c.byref(ov), c.byref(n), 0):
                    raise c.WinError(c.get_last_error())
                if n.value != len(buf):
                    raise OSError("short HID report")
            if buf[0] != bytes(1):
                raise OSError("unexpected HID report ID")
            reply = c.string_at(c.addressof(buf) + 1, self.rx - 1)
            self.queue.popleft()
            self.free.append(pair)
            return reply
        except BaseException:
            self.partial = True
            self.close()
            raise

    def close(self):
        if self.handle is None:
            return
        if self.queue:
            self.cancel(self.handle, None)
            for pair in self.queue:
                for ov, buf in pair:
                    self.result(self.handle, c.byref(ov), c.byref(D()), 1)
            self.queue.clear()
        for pair in self.pool:
            for ov, buf in pair:
                if ov.event:
                    self.release(ov.event)
        self.free.clear()
        self.pool.clear()
        self.release(self.handle)
        self.handle = None
