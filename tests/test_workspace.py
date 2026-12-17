import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from test_cli import MockDAP, ROOT, BUILD
from cli import parse
from commands import export_argv, powershell
from models import Request
from service import firmware
from session import Session
from symbol_catalog import children, Node, search
from tui.app import App
from tui.state import State, spark
from tui.terminal import fit
import presets


class Configuration(unittest.TestCase):
    def test_openocd_precedence(self):
        with patch.dict(os.environ, {"OPENOCD_PATH": ""}):
            self.assertEqual(parse(["read"]).openocd, "openocd")
            os.environ["OPENOCD_PATH"] = "custom path/openocd"
            self.assertEqual(parse(["read"]).openocd, Request("read").openocd)
            self.assertEqual(Request("read").openocd, "custom path/openocd")
            self.assertEqual(parse(["read", "--openocd", "override"]).openocd, "override")


class Workspace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.elf = str(BUILD / "multi.elf")
        subprocess.run([os.getenv("ARM_GCC", "arm-none-eabi-gcc"), "-g", "-mcpu=cortex-m4",
                        "-nostdlib", "-Wl,-e,first", "-Wl,-Tdata=0x20000000",
                        *(ROOT / "tests" / f for f in ("definition.c", "consumer.c", "other.c")),
                        "-o", cls.elf], check=True)
        cls.fw = firmware(cls.elf)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.req = Request("read", ("dashboard.ticks",), elf=self.elf, json=True)

    def test_extern(self):
        self.assertEqual(self.fw.inspect("dashboard.ticks")["address"], "0x20000000")
        self.assertEqual(self.fw.inspect("dashboard.grid[1][1]")["offset"], 268)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.fw.inspect("duplicate")

    def test_input(self):
        proc = subprocess.run([sys.executable, "-B", BUILD / "scry.pyz", "--json", "inspect",
                               "--elf", str(self.path / "absent.elf"), "x"], capture_output=True)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout)["error_type"], "validation")

    def test_tree(self):
        self.assertEqual(search(self.fw.variables, "dshb"), ["dashboard"])
        grid = children(self.fw, Node("dashboard"))[1]
        row = children(self.fw, grid)[1]
        pages = children(self.fw, row)
        self.assertEqual(len(pages), 3)
        self.assertEqual(children(self.fw, pages[2])[0].path, "dashboard.grid[1][64]")

    def test_preset(self):
        file = self.path / "nested" / "test.json"
        presets.save(file, self.elf, self.req.expressions, 12)
        self.assertEqual(presets.load(file), (self.elf, ["dashboard.ticks"], 12))
        file.write_text("{}")
        with self.assertRaises(ValueError):
            presets.load(file)

    def test_roundtrip(self):
        req = replace(self.req, action="capture", backend="cmsis-dap", pipeline="auto",
                      count=10, csv="a b's.csv", metadata=True, wave="test.html")
        self.assertEqual(parse(export_argv(req)), req)
        self.assertIn("b''s", powershell(export_argv(req)))

    def test_state(self):
        state = State("READY")
        state.transition("watch")
        state.transition("capture")
        with self.assertRaises(ValueError):
            state.transition("watch")
        state.transition("done")
        self.assertEqual(state.activity, "RESULT")
        state.transition("watch")
        state.transition("error")
        self.assertEqual(state.session, "ERROR")

    def test_screen(self):
        app = App(self.req, self.path, True)
        self.addCleanup(app.close)
        for w, h in ((80, 24), (120, 35), (10, 4)):
            screen = app.screen(w, h, False)
            self.assertTrue(all(len(line) < w for line in screen))
            self.assertLess(len(screen), h)
        self.assertEqual(fit("\u4e2dabc", 4), "\u4e2dab")
        self.assertEqual(spark([1, None, 2], True), "\u2581 \u2588")
        self.assertEqual(spark([1, 1], False), "..")

    def test_session(self):
        req = Request("read", ("0x20001000:u32",), backend="cmsis-dap")
        device = MockDAP()
        session = Session(req)
        with patch("cmsis_dap.WindowsHID", return_value=device) as factory:
            try:
                session.execute(req, None)
                result = session.execute(replace(req, action="capture", count=64,
                                         csv=str(self.path / "a.csv"), wave=str(self.path / "a.html")), None)
                self.assertEqual(result["samples"], 64)
                self.assertTrue((self.path / "a.html").exists())
                session.execute(req, None)
                factory.assert_called_once()
                self.assertFalse(device.closed)
            finally:
                session.close()
            self.assertTrue(device.closed)

    def test_cancel(self):
        req = Request("capture", ("0x20001000:u32",), backend="cmsis-dap",
                      count=100, csv=str(self.path / "partial.csv"))
        device = MockDAP()
        session = Session(req)
        session.cancel.set()
        with patch("cmsis_dap.WindowsHID", return_value=device):
            with self.assertRaises(InterruptedError):
                session.execute(req, None)
        self.assertTrue(device.closed)

    def test_redirect(self):
        proc = subprocess.run([sys.executable, "-B", BUILD / "scry.pyz", "tui"],
                              stdin=subprocess.DEVNULL, capture_output=True)
        self.assertEqual(json.loads(proc.stdout)["error_type"], "validation")
        self.assertNotIn(b"\\x1b", proc.stdout)

    def test_demo(self):
        app = App(self.req, self.path, True)
        self.addCleanup(app.close)

        def finish():
            app.future.result(timeout=5)
            app.tick()

        app.open(self.elf)
        finish()
        app.key("/")
        for c in "dshb\r":
            app.key(c)
        app.key("RIGHT")
        app.key("DOWN")
        app.key(" ")
        app.key("w")
        app.tick()
        finish()
        with patch("tui.app.Path.cwd", return_value=self.path):
            app.key("c")
            app.text = "10"
            app.key("\r")
            finish()
        self.assertTrue(app.wave.exists())
        self.assertEqual(app.state.activity, "WATCHING")
        self.assertTrue(app.history["dashboard.ticks"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
