"""Read-only debug transport. One session per sampling stream."""
import secrets
import socket
import subprocess
import tempfile
import time
from functools import lru_cache
from contextlib import contextmanager
from typing import Protocol


class IDebugBackend(Protocol):
    # Native CMSIS-DAP plugins implement the same exact-length contract.
    def read(self, address: int, size: int) -> bytes: ...


class BatchReader(IDebugBackend, Protocol):
    def read_blocks(self, requests): ...


class FrameStreamer(BatchReader, Protocol):
    def stream_frames(self, requests, count): ...


class ProtocolError(ValueError):
    pass


class TargetStateError(ProtocolError):
    pass


@lru_cache(maxsize=512)
def read_spec(address, size):
    if not (0 < size <= 1024 and 0 <= address <= 2**32 - size):
        raise ValueError("invalid block")
    end = address + size
    base, limit = address & ~3, (end + 3) & ~3
    # Only widen within conventional SRAM below the bit-band aliases.
    if not (0x20000000 <= base and limit <= 0x20100000 and limit - base <= 1024):
        base, limit = address, end
    length = limit - base
    unit = 4 if (base | length) % 4 == 0 else 1
    return f"read_memory 0x{base:x} {unit*8} {length//unit}", unit, length, address-base, size


def decode_reply(spec, reply):
    _, unit, length, offset, size = spec
    try:
        data = b"".join(int(v, 0).to_bytes(unit, "little") for v in reply.split())
    except (ValueError, OverflowError) as exc:
        raise ProtocolError(f"read_memory failed: {reply[:200]!r}") from exc
    if len(data) != length:
        raise ProtocolError("unexpected memory response length")
    return data[offset:offset+size]


class OpenOCD:
    def __init__(self, sock, rsp=False):
        self.sock = sock
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.rsp = rsp
        self.buf = bytearray()

        self.deadline = None

    def set_remaining(self):
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("transaction deadline exceeded")
            self.sock.settimeout(remaining)

    def receive(self):
        self.set_remaining()
        return self.sock.recv(8192)

    def take(self, n):
        while len(self.buf) < n:
            chunk = self.receive()
            if not chunk:
                raise ConnectionError("OpenOCD disconnected")
            self.buf.extend(chunk)
        result = bytes(self.buf[:n])
        del self.buf[:n]
        return result

    def until(self, delimiter):
        while delimiter not in self.buf:
            if len(self.buf) > 65536:
                raise ProtocolError("oversized response")
            chunk = self.receive()
            if not chunk:
                raise ConnectionError("truncated response")
            self.buf.extend(chunk)
        length = self.buf.index(delimiter)
        if length > 65536:
            raise ProtocolError("oversized response")
        return self.take(length + 1)[:-1]

    def tcl(self, cmd):
        self.sock.sendall(cmd.encode("ascii") + b"\x1a")
        return self.until(b"\x1a").strip()

    def memory_packet(self, address, size):
        body = f"m{address:x},{size:x}".encode()
        self.deadline = time.monotonic() + 3
        self.sock.settimeout(3)
        self.sock.sendall(b"$" + body + b"#%02x" % (sum(body) & 255))
        if self.take(1) != b"+":
            raise ProtocolError("missing RSP ACK")
        for _ in range(257):
            if self.take(1) != b"$":
                raise ProtocolError("invalid RSP frame")
            payload = self.until(b"#")
            if self.take(2).lower() != b"%02x" % (sum(payload) & 255):
                raise ProtocolError("RSP checksum mismatch")
            self.set_remaining()
            self.sock.sendall(b"+")
            if not payload.startswith(b"O"):
                try:
                    return bytes.fromhex(payload.decode("ascii"))
                except ValueError as exc:
                    raise ProtocolError("invalid RSP data") from exc
        raise ProtocolError("too many RSP console packets")

    def read(self, address, size):
        spec = read_spec(address, size)
        if not self.rsp:
            return decode_reply(spec, self.tcl(spec[0]))
        data = self.memory_packet(address, size)
        if len(data) != size:
            raise ProtocolError("unexpected memory response length")
        return data

    def read_blocks(self, requests):
        if self.rsp or len(requests) <= 1:
            return [self.read(*request) for request in requests]
        specs = [read_spec(*request) for request in requests]
        result = []
        # Bound replies below 64 KiB even for 1024 byte tokens per block.
        for i in range(0, len(specs), 4):
            batch = specs[i:i+4]
            commands = " ".join(f"[{spec[0]}]" for spec in batch)
            reply = self.tcl(f"join [list {commands}] |")
            parts = reply.split(b"|")
            if len(parts) != len(batch):
                raise ProtocolError(f"invalid batch response: {reply[:200]!r}")
            result.extend(decode_reply(spec, part) for spec, part in zip(batch, parts))
        return result


@contextmanager
def server(args):
    if getattr(args, "backend", None) == "cmsis-dap":
        yield None
        return
    if args.rsp and (args.start or not args.live_rsp_confirmed):
        raise ValueError("RSP requires external server and --live-rsp-confirmed")
    port = args.port or (3333 if args.rsp else 6666)
    if not args.start:
        yield port, None
        return
    if args.speed <= 0:
        raise ValueError("invalid SWD speed")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", args.port or 0))
        port = probe.getsockname()[1]
    token = secrets.token_hex(16)
    command = [args.openocd, "-d0", "-c", "bindto 127.0.0.1", "-c", "gdb_port disabled",
               "-c", "telnet_port disabled", "-c", f"tcl_port {port}",
               "-f", args.interface, "-c", "transport select swd", "-f", args.target,
               *(["-c", "$_TARGETNAME configure -event examine-end {}"]
                 if args.target == "target/stm32f4x.cfg" else []),
               "-c", f"adapter speed {args.speed}", "-c", f"set ai_session {token}",
               "-c", "init"]
    # A file avoids pipe backpressure during long captures.
    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                stderr=errors, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            yield port, (proc, token, errors)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)


@contextmanager
def connect(args, endpoint):
    if getattr(args, "backend", None) == "cmsis-dap":
        from cmsis_dap import CMSISDAP, WindowsHID
        io = WindowsHID(args.dap_serial, args.dap_vid, args.dap_pid)
        with CMSISDAP(io, args.speed, args.pipeline, args.burst,
                      banked=getattr(args, "banked", False)) as backend:
            yield backend
        return
    port, owner = endpoint
    deadline = time.monotonic() + 6
    while True:
        if owner and owner[0].poll() is not None:
            proc, token, errors = owner
            errors.seek(0, 2)
            errors.seek(max(0, errors.tell() - 2048))
            detail = errors.read(2048).decode(errors="replace").strip().replace(token, "***")
            raise ConnectionError(f"managed OpenOCD exited ({proc.returncode}): {detail}")
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=1)
            break
        except OSError:
            if not owner or time.monotonic() >= deadline:
                raise
            time.sleep(.05)
    with sock:
        sock.settimeout(3)
        backend = OpenOCD(sock, args.rsp)
        if owner and backend.tcl("set ai_session") != owner[1].encode():
            raise ConnectionError("wrong managed session")
        yield backend


