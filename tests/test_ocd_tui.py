import asyncio
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from ocd_tui import OcdAsciiApp, Request, SymbolTree, Input, DataTable, Button, _ascii_meter
from textual.widgets import TabbedContent

ELF = str(ROOT / "build/multi.elf")


class Slow:
    def __init__(self):
        self.cancel = threading.Event()
        self.release = threading.Event()
        self.stats = {}
        self.calls = []
        self.active = self.peak = 0

    def execute(self, req, fw):
        self.active += 1
        self.peak = max(self.active, self.peak)
        self.calls.append(req.action)
        try:
            if req.action == "read":
                self.release.wait(4)
                return {"values": {"dashboard.ticks": 42}}
            self.stats = {"samples": 12}
            if self.cancel.wait(4):
                raise InterruptedError()
            return {"samples": req.count}
        finally:
            self.active -= 1

    def close(self):
        self.peak = max(self.peak, self.active + 1)


class Interactions(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT / "build").mkdir(exist_ok=True)
        subprocess.run([os.getenv("ARM_GCC", "arm-none-eabi-gcc"), "-g", "-mcpu=cortex-m4",
                        "-nostdlib", "-Wl,-e,first", "-Wl,-Tdata=0x20000000",
                        *(ROOT / "tests" / f for f in ("definition.c", "consumer.c", "other.c")),
                        "-o", ELF], check=True)

    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.app = OcdAsciiApp(Request("read", elf=ELF), self.folder, demo=True)

    async def ready(self, pilot):
        await pilot.pause(.25)
        tree = self.app.query_one(SymbolTree)
        tree.focus()
        tree.move_cursor(tree.root.children[0])
        await pilot.press("space", "down", "space")
        self.assertEqual(self.app.selected, ["dashboard.ticks"])
        return tree

    async def test_keys(self):
        async with self.app.run_test(size=(80, 24)) as p:
            tree = await self.ready(p)
            self.assertIn("[-]", tree.root.children[0].label.plain)
            await p.press("delete", "enter")
            self.assertFalse(self.app.selected)
            await p.press("space", "delete")
            self.assertTrue(self.app.selected)
            node = tree.cursor_node
            self.app.query_one(DataTable).focus()
            await p.press("delete")
            self.assertFalse(self.app.selected)
            self.assertIn("[ ]", node.label.plain)
            await p.press("slash", "d", "space")
            self.assertEqual(self.app.query_one("#symbol-filter").value, "d ")
            await p.press("backspace", "down")
            self.assertIs(self.app.focused, tree)
            self.assertGreaterEqual(self.app.query_one("#right-pane").size.width, 50)

    async def test_double_click(self):
        async with self.app.run_test() as p:
            tree = await self.ready(p)
            await p.click(tree, offset=(7, 1), times=2)
            self.assertFalse(self.app.selected)
            await p.click(tree, offset=(7, 0), times=2)
            self.assertFalse(tree.root.children[0].is_expanded)
            self.assertIn("[+]", tree.root.children[0].label.plain)

    async def test_success(self):
        app = self.app
        async with app.run_test(size=(80, 24)) as p:
            await self.ready(p)
            app.auto_open = True
            with patch("ocd_tui.webbrowser.open") as browser, patch("ocd_tui.Path.cwd", return_value=self.folder):
                await p.press("w", "c")
                await p.pause(.4)
                self.assertTrue(app.wave_path.is_file())
                self.assertTrue(app.watching)
                await p.press("o", "w", "d")
                self.assertEqual(browser.call_count, 2)
                self.assertFalse(app.connected)
            app.query_one(TabbedContent).active = "tab-cli"
            await p.press("delete")
            self.assertEqual(app.selected, ["dashboard.ticks"])

    async def test_search_reset(self):
        app = self.app
        async with app.run_test() as p:
            tree = await self.ready(p)
            await p.press("slash", "d", "s", "h", "enter")
            self.assertIs(app.focused, tree)
            self.assertEqual(tree.cursor_node.data.path, "dashboard")
            await p.press("enter", "t")
            self.assertEqual(app.query_one("#symbol-filter").value, "dsh")
            self.assertTrue(tree.cursor_node.is_expanded)
            app.history["dashboard.ticks"] = [3, 5]
            app.history["other"] = [2]
            await p.press("R")
            self.assertFalse(app.history)
            await p.press("slash", "escape")
            self.assertIs(app.focused, tree)

    async def test_serial(self):
        app = self.app
        slow = app.session = Slow()
        async with app.run_test() as p:
            await self.ready(p)
            await p.press("w", "c")
            self.assertTrue(app.capturing)
            self.assertEqual(slow.calls, ["read"])
            slow.release.set()
            await p.pause(.2)
            self.assertIn("12/1000", app._status[0])
            await p.press("escape")
            await p.pause(.2)
            self.assertFalse(app.capturing or app.watching or app.connected)
            self.assertEqual(slow.peak, 1)
            self.assertEqual(slow.calls, ["read", "capture"])

    async def test_theme_inspector(self):
        app = self.app
        async with app.run_test() as p:
            tree = await self.ready(p)
            await p.press("down", "p", "w")
            await p.pause(.25)
            self.assertEqual(app._active_expr, "dashboard.grid")
            node = tree.cursor_node
            await p.press("up", "t")
            self.assertEqual(app._active_expr, "dashboard.grid")
            self.assertIs(tree.cursor_node.parent, node.parent)
            self.assertTrue(node.parent.is_expanded)
            self.assertEqual(app.theme, "ocd-phosphor")
            await p.press("w", "p", "r")
            self.assertFalse(app.history)

    async def test_validation(self):
        app = self.app
        async with app.run_test() as p:
            await self.ready(p)
            for bad in ("", "nan", "-2", "0", "1.5"):
                app.query_one("#count-input").value = bad
                await p.press("c")
                self.assertIn("Count", app._status[0])
                self.assertFalse(app.capturing)
                lines = app.screen._compositor.render_strips()
                self.assertIn("Count", lines[-1].text)
                self.assertTrue(any("T:Theme" in line.text for line in lines))
            app.query_one("#count-input").value = "14"
            await p.pause()
            with patch("ocd_tui.subprocess.run") as clip:
                await p.press("y")
                self.assertEqual(clip.call_args.kwargs["input"].decode("utf-16-le"), app.command)
            with patch.object(app.session, "execute", side_effect=OSError("lost")):
                await p.press("w")
                await p.pause(.15)
                self.assertFalse(app.watching or app.connected or app._timer)
                self.assertFalse(app.query_one("#btn-watch").has_class("running"))
                self.assertIn("lost", app._status[0])

    async def test_dialogs(self):
        app = OcdAsciiApp(Request("read"), self.folder, True)
        async with app.run_test() as p:
            await p.press("f2")
            app.screen.query_one(Input).value = ELF
            await p.press("enter")
            await p.pause(.3)
            self.assertTrue(app.fw)
            await p.press("a")
            app.screen.query_one(Input).value = "dashboard.grid[0][2]"
            await p.press("enter", "ctrl+s")
            app.screen.query_one(Input).value = "demo"
            await p.press("enter", "f3")
            app.screen.query_one(Input).value = "demo"
            await p.press("enter")
            await p.pause(.25)
            self.assertEqual(app.selected, ["dashboard.grid[0][2]"])
            await p.press("f4")
            app.screen.query_one("#field-Hz").value = "5"
            await p.press("enter")
            self.assertEqual(app.rate, 5)

    async def test_collapse_left(self):
        async with self.app.run_test(size=(100, 24)) as p:
            tree = await self.ready(p)
            left = self.app.query_one("#left-pane")
            right = self.app.query_one("#right-pane")
            btn = self.app.query_one("#btn-symbols", Button)
            width_before = right.size.width
            self.assertFalse(left.has_class("collapsed"))
            self.assertEqual(str(btn.label), "S:<<")

            await p.press("s")
            await p.pause()
            self.assertTrue(left.has_class("collapsed"))
            self.assertEqual(str(btn.label), "S:>>")
            self.assertGreater(right.size.width, width_before)
            self.assertIs(self.app.focused, self.app.query_one(DataTable))

            await p.press("slash")
            await p.pause()
            self.assertFalse(left.has_class("collapsed"))
            self.assertEqual(str(btn.label), "S:<<")
            self.assertIs(self.app.focused, self.app.query_one("#symbol-filter"))

            await p.click("#btn-symbols")
            await p.pause()
            self.assertTrue(left.has_class("collapsed"))

            await p.press("ctrl+b")
            await p.pause()
            self.assertFalse(left.has_class("collapsed"))
            self.assertIs(self.app.focused, tree)

    async def test_watch_per_row_and_reorder(self):
        async with self.app.run_test(size=(110, 28)) as p:
            await self.ready(p)
            # Add a second variable via dialog
            await p.press("a")
            self.app.screen.query_one(Input).value = "dashboard.grid[0][2]"
            await p.press("enter")
            await p.pause()
            self.assertEqual(self.app.selected, ["dashboard.ticks", "dashboard.grid[0][2]"])
            self.assertEqual(self.app.watched, set())

            table = self.app.query_one(DataTable)
            table.focus()
            table.move_cursor(row=1)
            # Enable watch ONLY on the second variable
            await p.press("space")
            await p.pause(.2)
            self.assertTrue(self.app.watching)
            self.assertEqual(self.app.watched, {"dashboard.grid[0][2]"})
            self.assertNotIn("dashboard.ticks", self.app.history)
            self.assertIn("dashboard.grid[0][2]", self.app.history)

            # Move row 1 up to row 0 with 'k'
            await p.press("k")
            await p.pause()
            self.assertEqual(self.app.selected, ["dashboard.grid[0][2]", "dashboard.ticks"])
            self.assertEqual(table.cursor_row, 0)

            # Move row 0 down back to row 1 with 'j'
            await p.press("j")
            await p.pause()
            self.assertEqual(self.app.selected, ["dashboard.ticks", "dashboard.grid[0][2]"])
            self.assertEqual(table.cursor_row, 1)

            # Turn off watch on row 1 with 'w' -> watching stops automatically
            await p.press("w")
            await p.pause()
            self.assertEqual(self.app.watched, set())
            self.assertFalse(self.app.watching)

            # Remove row 1 with 'x'
            await p.press("x")
            await p.pause()
            self.assertEqual(self.app.selected, ["dashboard.ticks"])

    async def test_arrow_focus_switch(self):
        async with self.app.run_test(size=(100, 24)) as p:
            tree = await self.ready(p)
            table = self.app.query_one(DataTable)
            self.assertIs(self.app.focused, tree)

            await p.press("right")
            await p.pause()
            self.assertIs(self.app.focused, table)

            await p.press("left")
            await p.pause()
            self.assertIs(self.app.focused, tree)

            # Collapse sidebar, then press left from watch table -> auto-expand and focus tree
            await p.press("s")
            await p.pause()
            self.assertTrue(self.app.query_one("#left-pane").has_class("collapsed"))
            self.assertIs(self.app.focused, table)
            await p.press("left")
            await p.pause()
            self.assertFalse(self.app.query_one("#left-pane").has_class("collapsed"))
            self.assertIs(self.app.focused, tree)

    async def test_timed_record_and_early_stop(self):
        import csv
        async with self.app.run_test(size=(110, 28)) as p:
            await self.ready(p)
            await p.press("a")
            self.app.screen.query_one(Input).value = "dashboard.grid[0][2]"
            await p.press("enter")
            await p.pause()

            out_csv = self.folder / "sub" / "my_record.csv"
            await p.press("f5")
            await p.pause()
            # Up from row 0 -> top buttons; Right/Left across All / Watched / None; Down -> back to list
            await p.press("up")
            self.assertEqual(self.app.screen.focused.id, "btn-rec-all")
            await p.press("right", "right")
            self.assertEqual(self.app.screen.focused.id, "btn-rec-none")
            await p.press("left", "left", "down")
            self.assertEqual(self.app.screen.focused.id, "rec-vars")

            # Space unchecks row 0 (dashboard.ticks), keep row 1 (dashboard.grid[0][2])
            await p.press("space")
            await p.pause()
            # Down to row 1, toggle twice, then Down through Rate -> Duration -> Path -> Start <-> Cancel
            await p.press("down", "space", "space")
            await p.pause()
            self.assertEqual(self.app.screen.checked, {"dashboard.grid[0][2]"})
            await p.press("down")
            self.assertEqual(self.app.screen.focused.id, "rec-rate")
            self.app.screen.query_one("#rec-rate", Input).value = "25"
            await p.press("down")
            self.assertEqual(self.app.screen.focused.id, "rec-duration")
            self.app.screen.query_one("#rec-duration", Input).value = "5"
            await p.press("down")
            self.assertEqual(self.app.screen.focused.id, "rec-path")
            self.app.screen.query_one("#rec-path", Input).value = str(out_csv)
            await p.press("down")
            self.assertEqual(self.app.screen.focused.id, "btn-rec-start")
            await p.press("right")
            self.assertEqual(self.app.screen.focused.id, "btn-rec-cancel")
            await p.press("left", "enter")
            await p.pause(.25)
            self.assertTrue(self.app.recording)
            # Early stop with Escape
            await p.press("escape")
            await p.pause(.25)
            self.assertFalse(self.app.recording)
            self.assertTrue(out_csv.is_file())
            with out_csv.open("r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[0], ["Time (s)", "dashboard.grid[0][2]"])
            self.assertGreaterEqual(len(rows), 3)
            self.assertIn("Stopped early, saved", self.app._status[0])
            self.assertTrue(out_csv.with_suffix(".html").is_file())
            self.assertTrue(self.app.wave_path.samefile(out_csv.with_suffix(".html")))
            self.assertIn("dashboard.grid[0][2]", self.app.history)
            self.assertFalse(self.app.session.cancel.is_set())

    async def test_elf_picker_startup_and_browse(self):
        app = OcdAsciiApp(Request("read"), self.folder, demo=True, pick_elf=True)
        async with app.run_test(size=(100, 24)) as p:
            await p.pause(.1)
            self.assertEqual(app.screen.__class__.__name__, "ElfPickerModal")
            with patch("ocd_tui._pick_elf_windows", return_value=ELF) as picker:
                await p.click("#btn-elf-browse")
                await p.pause(.15)
                picker.assert_called_once()
                self.assertEqual(app.screen.query_one("#elf-path", Input).value, ELF)
            await p.press("down", "enter")
            await p.pause(.3)
            self.assertTrue(app.fw)

        app2 = OcdAsciiApp(Request("read"), self.folder, demo=True, pick_elf=True)
        async with app2.run_test(size=(100, 24)) as p:
            await p.pause(.1)
            await p.click("#btn-elf-cancel")
            await p.pause(.1)
            self.assertFalse(app2.is_running)

    async def test_add_paste(self):
        async with self.app.run_test(size=(100, 24)) as p:
            await self.ready(p)
            await p.press("a")
            await p.pause()
            inp = self.app.screen.query_one(Input)
            self.assertIs(self.app.screen.focused, inp)
            self.assertGreater(inp.size.width, 20)
            with patch("ocd_tui._read_clipboard", return_value=" `dashboard.grid[0][2]`\r\n"):
                await p.press("ctrl+v")
                await p.pause()
                self.assertEqual(inp.value, "`dashboard.grid[0][2]`")
                rendered = "\n".join(line.text for line in self.app.screen._compositor.render_strips())
                self.assertIn("dashboard.grid[0][2]", rendered)
            await p.press("enter")
            await p.pause()
            self.assertIn("dashboard.grid[0][2]", self.app.selected)

    async def test_bundled_motor_demo(self):
        from ocd_tui import CHANNELS, DEMO_ELF
        self.app.base = Request("read", elf=str(DEMO_ELF), backend="cmsis-dap")
        with patch("session.server", side_effect=AssertionError("hardware access")):
            async with self.app.run_test(size=(120, 32)) as pilot:
                for _ in range(40):
                    if self.app.history:
                        break
                    await pilot.pause(.05)
                self.assertEqual(set(self.app.history), set(CHANNELS))
                self.assertEqual(self.app._plan_summary(), "1 blk (32B)")
                self.assertEqual(self.app.command, "scry demo")
                self.assertFalse((self.folder / "recent.json").exists())

    async def test_direct_workspace_startup(self):
        async with self.app.run_test(size=(100, 32)) as p:
            self.assertIs(self.app.screen, self.app.default_screen)
            for _ in range(30):
                await p.pause(.05)
                if self.app.names:
                    break
            self.assertIs(self.app.screen, self.app.default_screen)
            self.assertIn("dashboard", self.app.names)

    def test_bar(self):
        self.assertIn("|", _ascii_meter([-2, 3, -1]).plain)
        self.assertEqual(_ascii_meter([0, 1], 2, True).plain, "[.@]")


if __name__ == "__main__":
    unittest.main(verbosity=2)

