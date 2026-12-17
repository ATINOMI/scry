import csv
import struct
import time
from collections import deque

import json
import io
import runpy
from contextlib import nullcontext
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
sys.path.insert(0, str(ROOT / "src"))
from cmsis_dap import CMSISDAP, WindowsHID, word
from backend import server, connect, OpenOCD
from sampler import blocks, Channel, Sampler


class MockOCD(socketserver.StreamRequestHandler):
    def handle(self):
        while True:
            raw = self.rfile.read(1)
            if not raw:
                return
            if raw == b"$":
                packet = b""
                while True:
                    ch = self.rfile.read(1)
                    if not ch:
                        return
                    if ch == b"#":
                        break
                    packet += ch
                assert self.rfile.read(2) == b"%02x" % (sum(packet) & 255)
                self.server.log.append(packet)
                data = b"01020304"
                self.wfile.write(b"+$" + data + (b"#00" if self.server.bad else
                                                 b"#%02x" % (sum(data) & 255)))
                if self.rfile.read(1) != b"+":
                    return
                continue
            while not raw.endswith(b"\x1a"):
                ch = self.rfile.read(1)
                if not ch:
                    return
                raw += ch
            self.server.log.append(raw)
            if len(self.server.log) == self.server.drop:
                return
            commands = [raw[:-1]]
            if raw.startswith(b"join [list ["):
                assert raw.endswith(b"]] |\x1a")
                commands = raw[12:-5].split(b"] [")
            parts = []
            for command in commands:
                cmd, addr, width, count = command.split()
                assert cmd == b"read_memory"
                value = 0x20000200 if addr == b"0x2000000c" else 7
                parts.append(b" ".join([hex(value).encode()] * int(count)))
            self.wfile.write(b"|".join(parts) + b"\x1a")


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        gcc = os.environ.get("ARM_GCC", "arm-none-eabi-gcc")
        cls.elf = BUILD / "mock.elf"
        subprocess.run([gcc, "-g", "-mcpu=cortex-m4", "-nostdlib", "-Wl,-e,root",
                        "-Wl,-Tdata=0x20000000", ROOT / "tests/fixture.c", "-o", cls.elf],
                       check=True, env=dict(os.environ, TMP=str(BUILD), TEMP=str(BUILD)))

    def setUp(self):
        self.s = socketserver.TCPServer(("127.0.0.1", 0), MockOCD)
        self.s.log, self.s.drop, self.s.bad = [], -1, False
        threading.Thread(target=self.s.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(self.s.server_close)
        self.addCleanup(self.s.shutdown)

    def cli(self, *args, ok=True):
        proc = subprocess.run([sys.executable, "-B", BUILD / "scry.pyz", "--json",
                               "--port", str(self.s.server_address[1]), *args],
                              capture_output=True, timeout=12)
        data = json.loads(proc.stdout)
        self.assertEqual((data["ok"], proc.returncode), (ok, int(not ok)), data)
        return data

    def test_clock(self):
        record = runpy.run_path(str(ROOT / "src/__main__.py"))["record"]
        for count in (1, 3):
            out = io.StringIO()
            stats = dict(samples=0, reads=0, reconnects=0)
            args = Mock(expressions=["x"], count=count, merge_gap=0, retries=0)
            backend = Mock()
            backend.read.return_value = bytes(4)
            clock = Mock()
            clock.perf_counter.side_effect = [10, 10.5, 10.625, 10.75]
            with patch.dict(record.__globals__, time=clock, server=lambda _: nullcontext(),
                            connect=lambda *_: nullcontext(backend)):
                record(args, [Channel("x", "unsigned", 4, (0,))], out, stats)
            self.assertEqual(stats["startup_ms"], 500)
            self.assertEqual(stats["hz"], 8 if count > 1 else 0)
            self.assertEqual(out.getvalue().splitlines()[1], "0.0,0")

    def test_alignment(self):
        backend = OpenOCD(Mock())
        backend.tcl = Mock(return_value=b"0x04030201 0x08070605")
        self.assertEqual(backend.read(0x20000001, 5), bytes(range(2, 7)))
        backend.tcl.assert_called_with("read_memory 0x20000000 32 2")
        for addr in (0xffffffff, 0x40000001, 0x22000001):
            backend.tcl.return_value = b"7"
            self.assertEqual(backend.read(addr, 1), bytes([7]))
            backend.tcl.assert_called_with(f"read_memory {addr:#x} 8 1")
        with self.assertRaises(ValueError):
            backend.read(0xffffffff, 2)
        backend.tcl.return_value = b"7 " * 1024
        self.assertEqual(len(backend.read(0x20000001, 1024)), 1024)
        backend.tcl.assert_called_with("read_memory 0x20000001 8 1024")

    def test_batch_capture(self):
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            path = Path(directory) / "batch.csv"
            result = self.cli("capture", "0x20000200:u32", "0x20000001:u8",
                              "0x20000062:u8", "0x20000400:u32", "--merge-gap", "128",
                              "--count", "500", "--csv", path)
            self.assertEqual(result["reads"], 1500)
            self.assertEqual(self.s.log, [b"join [list [read_memory 0x20000000 32 25] "
                             b"[read_memory 0x20000200 32 1] [read_memory 0x20000400 32 1]] |\x1a"] * 500)
            with path.open() as f:
                rows = list(csv.reader(f))[1:]
            self.assertEqual(rows[0][0], "0.0")
            self.assertEqual(rows[-1][1:], ["7", "0", "0", "7"])
            self.assertGreater(result["startup_ms"], 0)
            self.assertAlmostEqual(result["hz"], 499 / float(rows[-1][0]))

    def test_batch_validation(self):
        backend = OpenOCD(Mock())
        for reply in (b"7", b"7 7|", b"7|error"):
            backend.tcl = Mock(return_value=reply)
            with self.assertRaises(ValueError):
                backend.read_blocks([(0, 4), (8, 4)])

    def test_layout(self):
        backend = Mock(spec=["read"])
        backend.read.side_effect = lambda addr, size: addr.to_bytes(size, "little")
        with patch("sampler.blocks", wraps=blocks) as planner:
            sampler = Sampler([Channel(str(i), "unsigned", 4, (i,)) for i in (8, 0)], 0)
            for _ in range(3):
                self.assertEqual(sampler.sample(backend), ([8, 0], 2))
            self.assertEqual(planner.call_count, 1)
        sampler = Sampler([Channel("ptr", "address", 0, (8, 4))], 0)
        backend.read.side_effect = [i.to_bytes(4, "little") for i in (12, 24)]
        self.assertEqual(sampler.sample(backend), ([16], 1))
        self.assertEqual(sampler.sample(backend), ([28], 1))

    @patch("backend.subprocess.Popen")
    def test_startup_error(self, popen):
        popen.return_value.poll.return_value = 1
        args = Mock(start=True, rsp=False, port=None, speed=8000)
        with server(args) as endpoint:
            errors = popen.call_args.kwargs["stderr"]
            errors.write(b"x" * 3000 + b"startup failed")
            with self.assertRaisesRegex(ConnectionError, "startup failed") as caught:
                with connect(args, endpoint):
                    self.fail()
            self.assertLess(len(str(caught.exception)), 2200)
        self.assertTrue(errors.closed)

    def test_blocks(self):
        self.assertEqual(len(blocks([(0, 4, 1), (2, 6, 2), (8, 9, 3)], 1)), 2)
        self.assertEqual(len(blocks([(0, 4, 1), (1024, 1028, 2)], 2048)), 2)

    def test_dynamic_burst(self):
        main = runpy.run_path(str(ROOT / "src/__main__.py"))["main"]
        argv = ["cli", "capture", "--backend", "cmsis-dap", "--elf", str(self.elf),
                "--burst", "2", "root.next->arr[1]"]
        with patch("cmsis_dap.WindowsHID") as factory, patch.object(sys, "argv", argv), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(main(), 1)
            self.assertIn("dynamic", json.loads(out.getvalue())["error"])
            factory.assert_not_called()

    def test_offline(self):
        result = self.cli("inspect", "--elf", self.elf, "root.arr[2]")
        self.assertEqual(result["symbols"][0]["offset"], 8)
        self.cli("inspect", "--elf", self.elf, "root.arr[3]", ok=False)
        self.assertFalse(self.s.log)

    def test_pointer(self):
        expr = "root.next->arr[1]"
        result = self.cli("read", "--elf", self.elf, expr)
        self.assertEqual(result["values"][expr], 7)
        self.assertEqual(self.s.log[-1], b"read_memory 0x20000204 32 1\x1a")

    def test_capture(self):
        self.s.drop = 3
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            path = Path(directory) / "test.csv"
            html = path.with_suffix(".html")
            args = ["capture", "0x20000000:u32", "0x20000008:i32", "--merge-gap", "4",
                    "--csv", path, "--wave", html, "--count", "500"]
            result = self.cli(*args, "--retries", "1")
            self.assertEqual(result["reconnects"], 1)
            self.assertEqual(self.s.log, [b"read_memory 0x20000000 32 3\x1a"] * 501)
            with path.open() as f:
                rows = list(csv.reader(f))
            self.assertEqual(len(rows), 501)
            self.assertEqual(rows[-1][1:], ["7", "7"])
            self.assertIn("<canvas", html.read_text(encoding="utf8"))
            self.cli(*args, ok=False)

    def test_partial(self):
        self.s.drop = 2
        with tempfile.TemporaryDirectory(dir=BUILD) as directory:
            path = Path(directory) / "test.csv"
            html = path.with_suffix(".html")
            result = self.cli("capture", "0x1:u8", "--csv", path, "--wave", html, ok=False)
            self.assertEqual(result["samples"], 1)
            self.assertTrue(html.exists())
            self.cli("wave", "--csv", path, "--wave", path.with_name("again.html"))

    def test_rsp(self):
        args = ["read", "--rsp", "0x100:u32"]
        self.cli(*args, ok=False)
        self.assertFalse(self.s.log)
        result = self.cli(*args, "--live-rsp-confirmed")
        self.assertEqual(result["values"]["0x100:u32"], 0x4030201)
        self.assertEqual(self.s.log, [b"m100,4"])
        self.s.bad = True
        self.cli(*args, "--live-rsp-confirmed", ok=False)

    @patch("backend.subprocess.Popen")
    def test_managed(self, popen):
        popen.return_value.poll.return_value = None
        args = Mock(start=True, rsp=False, port=None, speed=8000, target="target/stm32f4x.cfg")
        with server(args):
            cmd = popen.call_args.args[0]
            self.assertIn("adapter speed 8000", cmd)
            self.assertIn("$_TARGETNAME configure -event examine-end {}", cmd)
            self.assertNotIn("halt", cmd)
            self.assertNotIn("reset", cmd)
        popen.return_value.terminate.assert_called_once()


class MockDAP:
    capacity = 64

    def __init__(self, delay=0, fault=None, slots=16):
        self.delay, self.fault, self.slots = delay, fault, slots
        self.queue = deque()
        self.log, self.writes, self.bursts = [], [], []
        self.peak = self.frame = self.memory_packets = 0
        self.closed = False
        self.idr, self.csw, self.status = 0x24770011, 0x23000052, 0xf0000040
        self.select = 0
        self.mem = bytearray(bytes(range(256))*32)

    def submit(self, p):
        assert len(p) <= self.capacity and len(self.queue) < self.slots
        self.log.append(p)
        if p[0] == 5:
            reply = self.execute(p)
        elif p[0] == 0:
            reply = {254: bytes((0, 1, self.slots)),
                     255: struct.pack("<BBH", 0, 2, self.capacity)}[p[1]]
        else:
            assert p[0] in (2, 3, 4, 17, 18, 19)
            if p[0] == 3:
                assert not self.queue
            reply = bytes((p[0], int(p[0] == 2)))
        assert len(reply) <= self.capacity
        self.queue.append((time.perf_counter()+self.delay, reply.ljust(self.capacity, bytes(1))))
        self.peak = max(self.peak, len(self.queue))

    def execute(self, p):
        assert p[1] == 0
        i = 3
        data = bytearray()
        reads = 0
        for _ in range(p[2]):
            op = p[i]
            i += 1
            if op in (2, 6):
                data.extend(word(0x2ba01477 if op == 2 else self.status))
            elif op == 15 and self.select == 0xf0:
                data.extend(word(self.idr))
            elif self.select == 0x10 and op & 1:
                assert op in (3, 7, 11, 15) and self.unit == 4
                addr = ((self.tar & ~15) + (op & 12)) % len(self.mem)
                data.extend(self.mem[addr:addr+4])
                reads += 1
            elif op == 3:
                assert self.select == 0
                data.extend(word(self.csw))
            elif op == 15:
                assert self.tar >> 10 == self.page
                addr = self.tar % len(self.mem)
                if self.unit == 4:
                    assert not addr % 4
                    data.extend(self.mem[addr:addr+4])
                else:
                    data.extend(word(self.mem[addr] << (8*(addr%4))))
                self.tar += self.unit
                reads += 1
            else:
                assert op in (0, 4, 8, 1, 5)
                value = int.from_bytes(p[i:i+4], "little")
                i += 4
                self.writes.append((op, value))
                if op == 8:
                    self.select = value
                if op == 1:
                    assert value in (0x23000010, 0x23000012)
                    self.unit = 1 << (value & 7)
                if op == 5:
                    self.tar, self.page = value, value >> 10
                    if value == 0x20001000:
                        self.frame += 1
                        self.mem[4096:4100] = word(self.frame)
                        self.mem[4192:4196] = word(1000+self.frame)
        assert i == len(p)
        if reads:
            self.bursts.append(reads)
            self.memory_packets += 1
            if self.memory_packets == self.fault:
                return bytes((5, 0, 4))
        return bytes((5, p[2], 1)) + data

    def recv(self, timeout):
        ready, reply = self.queue[0]
        # Limit spinning to this short offline benchmark. Python 3.9 on
        # Windows may round a 1.5 ms sleep up to a full scheduler tick.
        while time.perf_counter() < ready:
            pass
        self.queue.popleft()
        return reply

    def close(self):
        self.closed = True


class NativeTests(unittest.TestCase):
    def test_overlapped_reports(self):
        # Bypass the constructor entirely. No DLL calls or device discovery.
        hid = object.__new__(WindowsHID)
        hid.queue = deque()
        hid.pool, hid.free = [], deque()
        hid.reset = Mock(return_value=1)
        hid.capacity, hid.rx, hid.tx = 64, 65, 66
        hid.handle = 123
        hid.event = Mock(side_effect=range(1, 35))
        hid.cancel = Mock()
        hid.release = Mock()
        hid.wait = Mock(return_value=0)
        hid.write = Mock(return_value=1)
        hid.read = Mock(return_value=1)

        def complete(handle, ptr, n, wait):
            n._obj.value = 65 if ptr._obj.event % 2 == 0 else 66
            return 1

        hid.result = Mock(side_effect=complete)
        hid.reserve(16)
        first = hid.free[0]
        for i in range(16):
            hid.submit(bytes([i]))
            self.assertEqual(hid.queue[-1][0][1].raw, bytes([0, i])+bytes(64))
            hid.queue[-1][1][1][1] = i
        hid.wait.assert_not_called()
        for i in range(16):
            self.assertEqual(hid.recv(2), bytes([i])+bytes(63))
        hid.submit(bytes([3]))
        self.assertIs(hid.queue[0], first)
        self.assertEqual(hid.event.call_count, 32)
        self.assertEqual(hid.reset.call_count, 34)
        hid.wait.return_value = 258
        with self.assertRaises(TimeoutError):
            hid.recv(.1)
        hid.close()
        hid.cancel.assert_called_once_with(123, None)
        self.assertEqual(hid.release.call_count, 33)

    def test_pool_partial_failure(self):
        hid = object.__new__(WindowsHID)
        hid.pool, hid.queue, hid.free = [], deque(), deque()
        hid.tx = hid.rx = 65
        hid.handle, hid.capacity = 123, 64
        hid.event = Mock(side_effect=range(1, 5))
        hid.reset = hid.write = Mock(return_value=1)
        hid.read = Mock(side_effect=[1, OSError("read failed")])
        hid.cancel, hid.result, hid.release = Mock(), Mock(), Mock()
        hid.reserve(2)
        hid.submit(b"a")
        with self.assertRaisesRegex(OSError, "read failed"):
            hid.submit(b"b")
        hid.cancel.assert_called_once_with(123, None)
        self.assertTrue(all(call.args[-1] == 1 for call in hid.result.call_args_list))
        self.assertGreaterEqual(hid.result.call_count, 3)
        self.assertEqual([call.args[0] for call in hid.release.call_args_list], [1, 2, 3, 4, 123])
        self.assertFalse(hid.outstanding)
        hid.close()
        self.assertEqual(hid.release.call_count, 5)

    def native_cli(self, device, *args):
        main = runpy.run_path(str(ROOT / "src/__main__.py"))["main"]
        with patch("cmsis_dap.WindowsHID", return_value=device) as factory, \
                patch.object(sys, "argv", ["cli", "--json", *args]), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            code = main()
            result = json.loads(out.getvalue())
            self.assertEqual(code, int(not result["ok"]))
            return result, factory

    def test_probe_only_info(self):
        data = {1: b"ATK\0", 2: b"HSWLDBG", 3: b"ABC", 4: b"2.1", 9: b"",
                240: b"U\0", 241: word(48000000), 253: word(8192),
                254: bytes([16]), 255: bytes([0, 1])}
        device = Mock(rx=257, tx=258)
        device.recv.side_effect = [bytes((0, len(v))) + v for v in data.values()]
        result, factory = self.native_cli(device, "probe", "--dap-serial", "ABC")
        factory.assert_called_once_with("ABC", None, None, flush=False)
        self.assertEqual([call.args[0] for call in device.submit.call_args_list],
                         [bytes((0, key)) for key in data])
        device.close.assert_called_once()
        self.assertTrue(result["ok"], result)
        self.assertEqual([result[k] for k in ("vendor", "product", "serial", "protocol_version",
                         "fw_version", "timestamp_clock", "swo_buffer_size", "packet_count",
                         "packet_size", "hid_rx", "hid_tx")],
                         ["ATK", "HSWLDBG", "ABC", "2.1", None, 48000000, 8192, 16, 256, 257, 258])
        self.assertEqual(result["capabilities"], dict(swd=True, jtag=False, swo_uart=True,
                         swo_manchester=False, atomic=True, timestamp=False, swo_streaming=True))
        hid = object.__new__(WindowsHID)
        hid.open = Mock(return_value=123)
        dll = Mock()
        hid._open_path(dll, "mock", flush=False)
        dll.HidD_FlushQueue.assert_not_called()

    def test_probe_bad_length(self):
        device = Mock(rx=65, tx=65)
        device.recv.return_value = bytes([0, 3, 1])
        result, _ = self.native_cli(device, "probe")
        self.assertFalse(result["ok"])
        device.close.assert_called_once()
        device.submit.assert_called_once_with(bytes([0, 1]))

    def test_auto(self):
        self.assertEqual(self.capture(MockDAP(), depth="auto")["pipeline"], 4)
        for blocks, depth in [([(0, 32)], 16), ([(0, 36)], 4), ([(0, 4), (32, 4)], 4)]:
            dev = MockDAP()
            with CMSISDAP(dev, pipeline="auto") as dap:
                list(dap.stream_frames(blocks, 20))
                self.assertEqual((dev.peak, dap.info["pipeline"]), (depth, depth))
        result, _ = self.native_cli(MockDAP(slots=3), "read", "--backend", "cmsis-dap",
                                    "--pipeline", "auto", "0x20000000:u32")
        self.assertEqual(result["pipeline"], 3)

    def test_banked_frames(self):
        for length in (1, 4, 7, 12, 15, 16):
            dev = MockDAP()
            dev.capacity = 256
            with CMSISDAP(dev, pipeline="auto", burst="auto", banked=True) as dap:
                rows = list(dap.stream_frames([(0x20000020, length)], 31))
                self.assertTrue(dap.info["banked"])
                self.assertEqual(dap.info["burst"], 15)
                self.assertEqual(len(rows), 31)
                for (block,), _ in rows:
                    self.assertEqual(block, dev.mem[32:32+length])
                words = (length+3)//4
                self.assertEqual(dev.bursts, [words, words, words*15, words*15, words])
                self.assertEqual(dev.select, 0)
                self.assertEqual(dev.writes.count((5, 0x20000020)), 2)
                self.assertIn(bytes((5, 0, words*15)) + bytes((3, 7, 11, 15))[:words]*15,
                              dev.log)

    def test_banked_fallback(self):
        for reason in ("mismatch", "transfer"):
            dev = MockDAP(fault=2 if reason == "transfer" else None)
            execute = dev.execute
            def corrupt(p):
                result = execute(p)
                if reason == "mismatch" and dev.memory_packets == 2 and dev.select == 16:
                    return result[:-1] + bytes([result[-1] ^ 1])
                return result
            with patch.object(dev, "execute", corrupt), CMSISDAP(dev, burst=3, banked=True) as dap:
                rows = list(dap.stream_frames([(0x20000010, 16)], 7))
                self.assertFalse(dap.info["banked"])
                self.assertEqual(dap.info["banked_fallback"], reason)
                self.assertEqual(dev.select, 0)
                self.assertEqual([bytes(b) for (b,), _ in rows], [bytes(dev.mem[16:32])]*7)

    def test_banked_cleanup(self):
        for fault in (None, 4):
            dev = MockDAP(fault=fault)
            with CMSISDAP(dev, pipeline=4, banked=True) as dap:
                stream = dap.stream_frames([(0x20000000, 16)], 20)
                next(stream)
                self.assertEqual(dev.select, 16)
                with self.assertRaisesRegex(ValueError, "banked stream"):
                    dap.read(0x20000004, 4)
                if fault:
                    with self.assertRaisesRegex(ValueError, "DAP transfer failed"):
                        next(stream)
                stream.close()
                self.assertEqual((dev.select, dap.pending, len(dev.queue)), (0, 0, 0))
                self.assertEqual(dap.read(0x20000004, 4), bytes(range(4, 8)))

    def test_banked_ineligible(self):
        for blocks in ([(0x20000004, 4)], [(0x20000000, 17)], [(0x40000000, 16)],
                       [(0x20000000, 4), (0x20000008, 4)]):
            dev = MockDAP()
            with CMSISDAP(dev, burst="auto", banked=True) as dap:
                list(dap.stream_frames(blocks, 5))
                self.assertEqual(dap.info["banked_fallback"], "layout")
                self.assertNotIn((8, 16), dev.writes)
                if len(blocks) > 1 or blocks[0][0] == 0x40000000:
                    self.assertEqual(dap.info["burst"], 1)

    def test_banked_segment_and_fault(self):
        dev = MockDAP(fault=2)
        with CMSISDAP(dev, banked=True) as dap:
            dev.status |= 0x20
            with self.assertRaisesRegex(ValueError, "sticky"):
                list(dap.stream_frames([(0x20000000, 16)], 10))
            self.assertEqual((dev.select, dev.memory_packets), (0, 2))
            dev.status &= ~0x20
            rows = list(dap.stream_frames([(0x20000000, 16)], 10))
            self.assertEqual(len(rows), 10)
            self.assertEqual(dev.select, 0)
            self.assertTrue(dap.info["banked"])
            self.assertNotIn("banked_fallback", dap.info)

    def test_banked_cli_limits(self):
        for args in (["read", "--backend", "cmsis-dap", "--banked"],
                     ["capture", "--banked"],
                     ["capture", "--backend", "cmsis-dap", "--banked", "--consistency",
                      "sequence", "--sequence-address", "0x20000004"],
                     ["capture", "--backend", "cmsis-dap", "--burst", "auto",
                      "--health-every", "30"]):
            result, factory = self.native_cli(MockDAP(), *args, "0x20000000:u32")
            self.assertFalse(result["ok"])
            factory.assert_not_called()

    def test_auto_burst_cli(self):
        dev = MockDAP()
        dev.capacity = 256
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.csv"
            r, _ = self.native_cli(dev, "capture", "--backend", "cmsis-dap", "--banked",
                                   "--burst", "auto", "--pipeline", "auto", "--count", "12",
                                   "--csv", str(path), "--metadata", "--merge-gap", "48",
                                   "0x20000000:u32", "0x2000002e:u8")
            self.assertTrue(r["ok"], r)
            self.assertEqual((r["burst"], r["pipeline"], r["banked"]), (5, 4, False))
            self.assertEqual(dev.bursts, [60, 60, 24])
            with path.open() as stream:
                rows = list(csv.reader(stream))[1:]
            self.assertEqual([(int(row[-3]), int(row[-2])) for row in rows],
                             [divmod(i, 5) for i in range(12)])

    def test_burst_tail(self):
        for count in (1, 3, 8, 10):
            device = MockDAP()
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "burst.csv"
                result, _ = self.native_cli(device, "capture", "--backend", "cmsis-dap",
                    "--burst", "4", "--pipeline", "auto", "--count", str(count),
                    "--csv", str(path), "--wave", str(path.with_suffix(".html")),
                    "0x20001000:u32", "0x20001060:u32")
                self.assertTrue(path.with_suffix(".html").exists(), result)
                self.assertTrue(result["ok"], result)
                with path.open() as stream:
                    rows = list(csv.reader(stream))[1:]
            self.assertEqual((result["burst"], result["samples"], result["pipeline"]), (4, count, 4))
            self.assertEqual(device.frame, count)
            self.assertEqual(device.bursts, [2 * min(4, count-i) for i in range(0, count, 4)])
            self.assertEqual([(int(a), int(b)) for _, a, b in rows],
                             [(i, 1000+i) for i in range(1, count+1)])
            for i in range(0, count, 4):
                self.assertEqual(len({row[0] for row in rows[i:i+4]}), 1)

    def test_burst_limits(self):
        for length, copies in ((4, 11), (32, 2), (64, 2), (4, 10**30)):
            dev = MockDAP()
            with CMSISDAP(dev, burst=copies) as dap, self.assertRaisesRegex(ValueError, "burst"):
                list(dap.stream_frames([(0, length)], 1))
            self.assertFalse(dev.memory_packets)
        for args in (["capture", "--burst", "2"], ["capture", "--burst", "0"],
                     ["capture", "--pipeline", "0"], ["capture", "--pipeline", "abc"]):
            result, factory = self.native_cli(MockDAP(), *args)
            self.assertFalse(result["ok"])
            factory.assert_not_called()

    def test_fast_decode(self):
        for code in "bBhHiIqQfd":
            kind = "float" if code in "fd" else "signed" if code.islower() else "unsigned"
            value = -1.25 if kind == "float" else -1 if kind == "signed" else 255
            data = struct.pack("<" + code, value)
            ch = Channel(code, kind, len(data), (1,))
            self.assertEqual(ch.decode(memoryview(b"x" + data), 1), value)
        for value in (float("nan"), float("inf")):
            self.assertIsNone(ch.decode(struct.pack("<d", value)))
        device = MockDAP()
        sampler = Sampler([Channel("x", "unsigned", 4, (0x20001000,))], 0)
        with CMSISDAP(device, burst=8) as dap:
            start = time.perf_counter()
            values = [v[0] for v, _, _ in sampler.frames(dap, 4096, time.perf_counter, True)]
            print("Mock burst decode: %.0f frames/s" % (4096 / (time.perf_counter() - start)))
        self.assertEqual(values, list(range(1, 4097)))
        self.assertEqual(device.memory_packets, 512)

    def test_attach_rejects_bad_state(self):
        for name, value, error in [
                ("idr", 0, "IDR"), ("idr", 0xffffffff, "IDR"),
                ("idr", 0x24770012, "IDR"), ("idr", 1, "IDR"),
                ("csw", 0x23000012, "CSW"), ("csw", 0x23000042, "CSW"),
                ("csw", 0x23000050, "CSW"),
                *(("status", 0xf0000040 | bit, "CTRL/STAT") for bit in (2, 16, 32, 128))]:
            with self.subTest(name=name, value=value):
                device = MockDAP()
                setattr(device, name, value)
                device.mem[:] = bytes(len(device.mem))
                with self.assertRaisesRegex(ValueError, error), CMSISDAP(device) as dap:
                    list(dap.stream_frames([(0x20000000, 16)], 500))
                self.assertEqual(device.memory_packets, 0)
                self.assertEqual(device.writes.count((0, 30)), 2)
                self.assertTrue(device.closed)

    def test_attach_recovers(self):
        device = MockDAP()
        execute = device.execute
        def glitch(packet):
            reply = execute(packet)
            if packet == bytes((5, 0, 1, 6)) and device.writes.count((0, 30)) == 1:
                return reply[:3] + word(0xf0000060)
            return reply
        with patch.object(device, "execute", glitch), CMSISDAP(device):
            self.assertEqual(device.writes.count((0, 30)), 2)

    def test_stream_health(self):
        device = MockDAP()
        device.mem[:] = bytes(len(device.mem))
        with CMSISDAP(device) as dap:
            self.assertEqual(dap.read(0x20000000, 4), bytes(4))
            device.status = 0x40
            with self.assertRaisesRegex(ValueError, "CTRL/STAT"):
                dap.read(0x20000000, 4)
            device.status = 0xf0000040
            device.csw = 0
            with self.assertRaisesRegex(ValueError, "CSW"):
                dap.read(0x20000000, 4)

    def test_capture_sticky(self):
        device = MockDAP()
        execute = device.execute
        def glitch(packet):
            reply = execute(packet)
            if device.memory_packets:
                device.status |= 32
            return reply
        with patch.object(device, "execute", glitch):
            result = self.capture(device, n=5)
        self.assertFalse(result["ok"])
        self.assertIn("CTRL/STAT", result["error"])
        self.assertEqual(result["samples"], 4)

    def test_flush_on_open(self):
        hid = object.__new__(WindowsHID)
        hid.open = Mock(return_value=123)
        dll = Mock()
        dll.HidD_FlushQueue.return_value = 0
        hid._open_path(dll, "mock")
        dll.HidD_FlushQueue.assert_called_once_with(123)
        hid._open_path(object(), "mock")

    def test_attach(self):
        io = MockDAP()
        with CMSISDAP(io, pipeline=30) as dap:
            self.assertEqual(dap.pipeline, 16)
            self.assertEqual(io.writes, [(0, 30), (8, 0), (4, 0x50000000),
                                         (8, 0xf0), (8, 0), (1, 0x23000012)])
            self.assertEqual(io.log[2:8], [bytes((2, 1)), bytes([17])+word(8000000),
                bytes((4, 0, 100, 0, 0, 0)), bytes((19, 0)),
                bytes((18, 152))+bytes([255])*8+bytes((158, 231))+bytes([255])*8+bytes(1),
                bytes((5, 0, 1, 2))])
        self.assertEqual(io.log[-1], bytes([3]))
        self.assertTrue(io.closed)

    def test_alignment_boundary_and_lanes(self):
        io = MockDAP()
        with CMSISDAP(io) as dap:
            self.assertEqual(dap.read(0x20000001, 98), io.mem[1:99])
            self.assertEqual(io.bursts, [15, 10])
            self.assertEqual(dap.read(0x200003fd, 98), io.mem[1021:1119])
            self.assertIn((5, 0x20000400), io.writes)
            self.assertEqual(dap.read(0x080003fd, 19), io.mem[1021:1040])
            self.assertEqual(io.unit, 4)
            self.assertEqual(dap.read(0x20000001, 1024), io.mem[1:1025])

    def test_packing(self):
        io = MockDAP()
        with CMSISDAP(io) as dap:
            self.assertEqual(dap.read_blocks([(0x20000000, 4), (0x20000104, 20)]),
                             [io.mem[:4], io.mem[260:280]])
            self.assertEqual(io.bursts, [6])
            dap.read_blocks([(0x20000000+i*8, 4) for i in range(15)])
            self.assertEqual(io.bursts[1:], [10, 5])

    def capture(self, device, n=37, depth=16):
        run = runpy.run_path(str(ROOT / "src/__main__.py"))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"samples.csv"
            argv = ["cli", "capture", "--csv", str(path), "--backend", "cmsis-dap",
                    "--count", str(n), "--pipeline", str(depth), "--merge-gap", "96",
                    "--dap-vid", "0x1234", "--dap-pid", "42", "--dap-serial", "abc",
                    "0x20001000:u32", "0x20001060:u32"]
            with patch("cmsis_dap.WindowsHID", return_value=device) as factory, \
                    patch.object(sys, "argv", argv), patch("sys.stdout", new_callable=io.StringIO) as out:
                run["main"]()
                result = json.loads(out.getvalue())
                factory.assert_called_once_with("abc", 4660, 42)
            with path.open() as stream:
                rows = list(csv.reader(stream))[1:]
        self.assertTrue(device.closed)
        self.assertFalse(device.queue)
        self.assertEqual(device.log[-1], bytes([3]))
        self.assertEqual([[int(a), int(b)] for _, a, b in rows],
                         [[i, i+1000] for i in range(1, len(rows)+1)])
        stamps = [float(row[0]) for row in rows]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(result["samples"], len(rows))
        return result

    def test_pipeline(self):
        device = MockDAP()
        result = self.capture(device)
        self.assertTrue(result["ok"], result)
        self.assertEqual((device.peak, device.memory_packets, result["samples"]), (16, 74, 37))
        self.assertEqual([result[k] for k in ("backend", "packet_size", "packet_count", "pipeline")],
                         ["cmsis-dap", 64, 16, 16])
        self.assertEqual(self.capture(MockDAP(slots=3), n=2)["pipeline"], 3)

    def test_fault(self):
        result = self.capture(MockDAP(fault=6))
        self.assertFalse(result["ok"])
        self.assertEqual(result["samples"], 2)
        self.assertIn("050004", result["error"])

    def test_interrupt(self):
        device = MockDAP()
        with self.assertRaises(KeyboardInterrupt), CMSISDAP(device) as dap:
            stream = dap.stream_frames([(0x20000000, 4)], 100)
            next(stream)
            stream.throw(KeyboardInterrupt)
        self.assertFalse(device.queue)
        self.assertEqual(device.log[-1], bytes([3]))

    def test_bad_replies(self):
        for header in (bytes((5, 2, 2)), bytes((5, 1, 1)), bytes((6, 2, 1))):
            device = MockDAP()
            with CMSISDAP(device) as dap:
                with patch.object(device, "execute", return_value=header):
                    with self.assertRaises(ValueError):
                        dap.read(0x20000000, 4)
            self.assertFalse(device.queue)

    def test_pointer(self):
        device = MockDAP()
        device.mem[4:8] = word(0x20000010)
        sampler = Sampler([Channel("field", "unsigned", 1, (0x20000004, 1))], 0)
        with CMSISDAP(device) as dap:
            frames = sampler.frames(dap, 2, time.perf_counter, True)
            self.assertEqual(next(frames)[:2], ([17], 2))
            device.mem[4:8] = word(0x20000020)
            self.assertEqual(next(frames)[:2], ([33], 2))

    def test_latency(self):
        rates = []
        for depth in (1, 16):
            device = MockDAP(delay=.0015)
            # 64 intervals, exactly eight full 16-packet windows.
            result = self.capture(device, 65, depth)
            self.assertTrue(result["ok"], result)
            self.assertEqual(device.peak, depth)
            rates.append(result["hz"])
        print("Mock 1.5 ms RTT, two packets/frame: %.1f vs %.1f Hz (%.2fx)" %
              (*rates, rates[1]/rates[0]))
        self.assertGreater(rates[1], 2*rates[0])


class RegressionTests(unittest.TestCase):
    def setUp(self):
        from argparse import Namespace
        self.args = Namespace(backend="openocd", expressions=["x"], count=1, retries=1,
                              merge_gap=0, burst=1)
        self.stats = dict(samples=0, reads=0, reconnects=0)
        self.out = io.StringIO()
        self.record = runpy.run_path(str(ROOT / "src/__main__.py"))["record"]
        self.plan = [Channel("x", "unsigned", 4, (0x20001000,))]

    def capture(self, factory):
        with patch.dict(self.record.__globals__, server=lambda _: nullcontext(), connect=factory):
            self.record(self.args, self.plan, self.out, self.stats)

    def test_disconnect_failure(self):
        from contextlib import contextmanager

        @contextmanager
        def session(*args):
            yield Mock(read=lambda *_: word(1))
            raise OSError("disconnect failed")

        with self.assertRaisesRegex(OSError, "disconnect"):
            self.capture(session)
        self.assertEqual(self.stats["reconnects"], 0)
        self.assertEqual(self.stats["stage"], "disconnect")

    def test_consistency(self):
        from backend import TargetStateError
        pointer = Channel("p", "unsigned", 4, (4, 0))
        for sampler in (Sampler([pointer], 0, verify=True), Sampler(self.plan, 0, sequence=4)):
            for final in (8, 12):
                backend = Mock()
                backend.read.side_effect = [word(8), word(23), word(final)]
                if final == 8:
                    self.assertEqual(sampler.sample(backend), ([23], 3))
                else:
                    with self.assertRaises(TargetStateError):
                        sampler.sample(backend)
        with self.assertRaisesRegex(TargetStateError, "busy"):
            Sampler(self.plan, 0, sequence=4).sample(Mock(read=lambda *_: word(1)))

    def test_writer_failure(self):
        from capture import OutputError
        self.args.count = 512
        for threaded in (False, True):
            self.args.async_csv = threaded
            self.out = Mock()
            self.out.write.side_effect = [1, OSError("disk full")]
            factory = Mock(return_value=nullcontext(Mock(read=lambda *_: word(1))))
            with self.assertRaisesRegex(OutputError, "disk full"):
                self.capture(factory)
            self.assertEqual(self.stats["reconnects"], 0)
            self.assertEqual(self.stats["samples"], 0)
            self.assertEqual(self.out.write.call_count, 2)
            factory.assert_called_once()

    def test_console_deadline(self):
        sock = Mock()
        sock.recv.side_effect = [b"+", b"$O#4f", b"$O#4f"]
        with patch("backend.time.monotonic", side_effect=[0, 1, 2, 2.5, 3.1]):
            with self.assertRaises(TimeoutError):
                OpenOCD(sock, True).read(0, 1)
        self.assertEqual(sock.recv.call_count, 2)

    def test_limit_with_delimiter(self):
        sock = Mock()
        sock.recv.side_effect = [b"a"*8192]*8 + [b"a#"]
        with self.assertRaisesRegex(ValueError, "oversized"):
            OpenOCD(sock).until(b"#")

    def test_reconnect_metadata(self):
        self.args.count = 2
        self.args.metadata = self.args.async_csv = self.args.metrics = True
        backend = Mock()
        backend.read.side_effect = [word(1), ConnectionError(), word(2)]
        self.capture(lambda *_: nullcontext(backend))
        _, a, b = list(csv.reader(io.StringIO(self.out.getvalue())))
        self.assertEqual(a[2:6], ["0", "0", "0", "0"])
        self.assertEqual(b[2:6], ["1", "1", "0", "0"])
        self.assertGreater(float(b[0]), float(a[0]))
        self.assertGreater(int(b[-1]), int(a[-1]))
        self.assertGreater(self.stats["metrics"]["max_gap_ms"], 0)

    def test_health_windows(self):
        self.args.backend = "cmsis-dap"
        self.args.count, self.args.health_every, self.args.burst = 11, 4, 2
        device = MockDAP()
        with CMSISDAP(device, burst=2) as dap:
            with patch.object(dap, "_check_state", wraps=dap._check_state) as check:
                self.capture(lambda *_: nullcontext(dap))
                self.assertEqual(check.call_count, 3)
        self.assertEqual(self.stats["last_checked_sample"], 10)
        self.assertEqual(device.memory_packets, 6)

    def test_overview(self):
        from waveform import render
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder)/"in.csv"
            target = source.with_suffix(".html")
            with source.open("w") as f:
                print("Time,x,y", file=f)
                for i in range(100000):
                    print(i, 1234567 if i == 250 else 0, -7654321 if i == 251 else 0,
                          sep=",", file=f)
            result = render(source, target, overview=100)
            self.assertEqual(result["samples"], 100000)
            self.assertLessEqual(result["plotted"], 600)
            for value in ("1234567", "-7654321"):
                self.assertIn(value, target.read_text(encoding="utf8"))

    def test_random_layout(self):
        import random
        rng = random.Random(912)
        memory = rng.randbytes(4096)
        backend = OpenOCD(Mock(), True)
        backend.read = lambda pos, n: memory[pos:pos+n]
        for _ in range(150):
            channels = [Channel(str(i), "unsigned", rng.choice((1, 2, 4, 8)),
                                (rng.randrange(4088),)) for i in range(40)]
            expected = [ch.decode(memory, ch.steps[0]) for ch in channels]
            actual, _ = Sampler(channels, rng.randrange(1025)).sample(backend)
            self.assertEqual(actual, expected)

    def test_mixed_layout(self):
        channels = [Channel("x", "unsigned", 4, (8,)),
                    Channel("p", "unsigned", 4, (0, 0))]
        sampler = Sampler(channels, 0, verify=True)
        backend = Mock()
        for address, data in [(4, word(9)+word(11)), (12, word(11)+word(9))]:
            backend.read.side_effect = [word(address), data, word(address)]
            self.assertEqual(sampler.sample(backend), ([11, 9], 3))

    def test_failed_checkpoint(self):
        from backend import TargetStateError
        self.args.backend = "cmsis-dap"
        self.args.count, self.args.health_every = 8, 4
        with CMSISDAP(MockDAP()) as dap:
            with patch.object(dap, "_check_state", side_effect=[None, TargetStateError("lost")]):
                with self.assertRaises(TargetStateError):
                    self.capture(lambda *_: nullcontext(dap))
        self.assertEqual(self.stats["last_checked_sample"], 3)
        self.assertEqual(self.stats["samples"], 7)

    def test_repeat_sessions(self):
        for _ in range(100):
            device = MockDAP()
            with CMSISDAP(device) as dap:
                list(dap.stream_frames([(0x20001000, 4)], 3))
            self.assertTrue(device.closed)
            self.assertFalse(device.queue)
            self.assertEqual(dap.pending, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

