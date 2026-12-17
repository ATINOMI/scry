"""High-density ASCII-Art Telemetry Workbench TUI for Scry (Textual)."""
from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import csv
import ctypes
from dataclasses import replace
from datetime import datetime
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from rich.text import Text
from rich.cells import cell_len
from textual.screen import ModalScreen
from textual.theme import Theme
import webbrowser
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import (
    Button,
    DataTable,
    Input,
    Static,
    TabbedContent,
    TabPane,
    Tree,
)

from commands import export_argv, powershell
from models import Request
import presets
from demo import CHANNELS, DemoBackend
from service import channels, firmware, make_sampler
from session import Session
from symbol_catalog import Node, children, search
from symbols import describe, live_plan, unwrap
from waveform import render as render_wave


THEMES = {
    "amber": {
        "name": "AMBER",
        "accent": "#ffb000",
        "dim": "#8a6620",
        "text": "#f4d99c",
        "ok": "#ffd166",
        "struct": "#ff8c42",
        "type": "#e0a96d",
    },
    "phosphor": {
        "name": "PHOSPHOR",
        "accent": "#39ff14",
        "dim": "#2a6f2a",
        "text": "#b8f7b8",
        "ok": "#70ff70",
        "struct": "#00e5a8",
        "type": "#80d880",
    },
    "cyan": {
        "name": "CYAN",
        "accent": "#38e8ff",
        "dim": "#2a6275",
        "text": "#d0f4ff",
        "ok": "#5ef2b8",
        "struct": "#8ab4ff",
        "type": "#ffd166",
    },
}


DEMO_ELF = (ROOT / "motor.elf" if (ROOT / "motor.elf").is_file()
            else ROOT / "scry/motor.elf")


def _short_type(fw, node: Node) -> tuple[str, bool]:
    if node.disabled:
        return "unsupported", False
    if node.stop:
        return f"[{node.start}..{node.stop - 1}]", True
    try:
        die = node.die or fw.root(node.path)[1]
        raw = unwrap(die)
        tag = raw.tag
        if tag in ("DW_TAG_structure_type", "DW_TAG_union_type", "DW_TAG_class_type"):
            info = describe(die)
            kind = "union" if tag == "DW_TAG_union_type" else "struct"
            return f"<{kind}:{info.get('bytes', 0)}B>", True
        if tag == "DW_TAG_array_type" or node.shape:
            info = describe(die)
            dims = info.get("shape") or node.shape
            shape_str = "".join(f"[{d}]" for d in dims) if dims else "[]"
            return f"<arr{shape_str}>", True
        info = describe(die)
        tname = info.get("type", "")
        short_map = {
            "uint8_t": "u8", "uint16_t": "u16", "uint32_t": "u32", "uint64_t": "u64",
            "int8_t": "i8", "int16_t": "i16", "int32_t": "i32", "int64_t": "i64",
            "unsigned char": "u8", "unsigned short": "u16", "unsigned int": "u32",
            "short": "i16", "int": "i32", "float": "f32", "fp32": "f32", "double": "f64",
        }
        return short_map.get(tname, tname or info.get("kind", "")), False
    except Exception:
        return "", False


def _ascii_meter(values, width=9, trend=False):
    valid = [v for v in values if v is not None and math.isfinite(v)]
    if not valid:
        return Text("[" + "." * width + "]")
    lo, hi = min(valid), max(valid)
    scale = max(abs(lo), abs(hi), 1e-300)
    def ratio(v):
        return (v/scale - lo/scale) / ((hi/scale - lo/scale) or 1)
    if trend:
        bar = "".join(".:-=+*#@"[round(7 * ratio(v))] if v is not None and math.isfinite(v)
                      else " " for v in values[-width:]).rjust(width)
    elif lo < 0 < hi:
        mid = width // 2
        v = valid[-1]
        n = round(abs(v) / scale * min(mid, width-mid-1))
        bar = ("#" * n if v < 0 else "").rjust(mid, "-") + "|"
        bar += ("#" * n if v > 0 else "").ljust(width-mid-1, "-")
    elif lo == hi:
        bar = ">".center(width, "=")
    else:
        bar = ("#" * round(width * ratio(valid[-1]))).ljust(width, "-")
    return Text("[" + bar + "]")


def _fmt_hex(value, tstr: str) -> str:
    if value is None or not math.isfinite(value):
        return "-"
    try:
        if tstr == "f32":
            bits = struct.unpack("<I", struct.pack("<f", float(value)))[0]
            return f"0x{bits:08X}"
        iv = int(value)
        if tstr in ("u8", "i8"):
            return f"0x{iv & 0xFF:02X}"
        if tstr in ("u16", "i16"):
            return f"0x{iv & 0xFFFF:04X}"
        return f"0x{iv & 0xFFFFFFFF:08X}"
    except Exception:
        return "-"


def _node_text(fw, node: Node, selected: set[str], palette: dict[str, str], expanded=False) -> Text:
    tlabel, expandable = _short_type(fw, node)
    txt = Text()
    if expandable:
        txt.append(("[-] " if expanded else "[+] ") + node.label, style=f"bold {palette['struct']}")
    else:
        checked = node.path in selected
        if checked:
            txt.append("[*] ", style=f"bold {palette['accent']}")
            txt.append(node.label, style=f"bold {palette['text']}")
        else:
            txt.append("[ ] ", style=palette["dim"])
            txt.append(node.label, style=palette["text"])
    if tlabel:
        txt.append(f" {tlabel}", style=palette["type"] if not expandable else palette["dim"])
    return txt


class SymbolTree(Tree):
    LINES = {key: ("  ", "| ", "+-", "\x60-") for key in Tree.LINES}
    ICON_NODE = ICON_NODE_EXPANDED = ""
    BINDINGS = [
        ("space", "activate", "Toggle"),
        ("enter", "activate", "Toggle"),
        ("right", "focus_watch", "Watch"),
    ]

    def action_activate(self):
        self.app.action_toggle_channel()

    def action_focus_watch(self):
        self.app.action_focus_watch()

    async def _on_click(self, event):
        event.prevent_default()
        event.stop()
        line = event.style.meta.get("line")
        if line is not None:
            self.focus()
            self.cursor_line = line
            if event.chain == 2:
                self.action_activate()


class WatchTable(DataTable):
    BINDINGS = [
        ("left", "focus_symbols", "Symbols"),
        ("space", "toggle_row_watch", "Watch"),
        ("enter", "toggle_row_watch", "Watch"),
        ("shift+up", "move_up", "Up"),
        ("k", "move_up", "Up"),
        ("shift+down", "move_down", "Down"),
        ("j", "move_down", "Down"),
        ("x", "remove_row", "Remove"),
        ("backspace", "remove_row", "Remove"),
    ]

    def action_focus_symbols(self):
        self.app.action_focus_symbols()

    def action_toggle_row_watch(self):
        self.app.action_toggle_row_watch()

    def action_move_up(self):
        self.app.action_move_watch(-1)

    def action_move_down(self):
        self.app.action_move_watch(1)

    def action_remove_row(self):
        self.app.action_remove_watch()


class Filter(Input):
    BINDINGS = [(key, "results", "Results") for key in ("enter", "down", "escape")]

    def action_results(self):
        tree = self.app.query_one(SymbolTree)
        tree.focus()
        if tree.root.children:
            tree.move_cursor(tree.root.children[0])


def _read_clipboard() -> str:
    """Read plain text from Windows clipboard via Win32 API."""
    if os.name != "nt":
        return ""
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u32.GetClipboardData.restype = ctypes.c_void_p
    if not u32.OpenClipboard(0):
        return ""
    try:
        handle = u32.GetClipboardData(13)  # CF_UNICODETEXT
        if not handle:
            return ""
        ptr = k32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            k32.GlobalUnlock(handle)
    finally:
        u32.CloseClipboard()


def _paste_into_input(widget) -> bool:
    if not isinstance(widget, Input):
        return False
    text = _read_clipboard().replace("\r", "").replace("\n", " ").strip()
    if text:
        widget.insert_text_at_cursor(text)
    return True


class Prompt(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Cancel")]
    DEFAULT_CSS = """
    Prompt { align: center middle; }
    Prompt > Vertical { width: 76; max-width: 96%; height: auto; padding: 1 2;
        border: ascii $primary; background: $surface; }
    Prompt Input { width: 1fr; height: 1; border: none; background: $panel; color: $foreground; padding: 0 1; }
    Prompt Input:focus { border: none; background: $primary 25%; color: #ffffff; }
    Prompt Horizontal { height: 1; }
    Prompt Static { width: 18; }
    """

    def __init__(self, title, fields):
        super().__init__()
        self.caption, self.fields = title, fields

    def compose(self):
        with Vertical() as box:
            box.border_title = self.caption + " | Enter OK / Esc Back"
            for label, value in self.fields.items():
                with Horizontal():
                    yield Static(label)
                    yield Input(str(value), id="field-" + label)

    def on_mount(self):
        inputs = list(self.query(Input))
        if inputs:
            inputs[0].focus()

    def on_input_submitted(self):
        self.dismiss({k: self.query_one("#field-" + k, Input).value.strip() for k in self.fields})

    def on_key(self, event):
        if event.key == "ctrl+v" and _paste_into_input(self.focused):
            event.stop()
            event.prevent_default()
            return
        if event.key not in ("up", "down"):
            return
        inputs = list(self.query(Input))
        if self.focused in inputs:
            idx = inputs.index(self.focused)
            nxt = idx - 1 if event.key == "up" else idx + 1
            if 0 <= nxt < len(inputs):
                inputs[nxt].focus()
                event.stop()
                event.prevent_default()


def _pick_elf_windows(initial_dir: str | None = None) -> str | None:
    """Open native Windows file dialog for selecting an ELF file."""
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    try:
        path = filedialog.askopenfilename(
            parent=root,
            title="Select ELF Firmware",
            initialdir=initial_dir or str(Path.cwd()),
            filetypes=[("ELF Firmware", "*.elf"), ("All Files", "*.*")],
        )
        return path or None
    finally:
        root.destroy()


class ElfPickerModal(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Cancel")]
    DEFAULT_CSS = """
    ElfPickerModal { align: center middle; }
    ElfPickerModal > Vertical { width: 86; max-width: 96%; height: auto;
        padding: 1 2; border: ascii $primary; background: $surface; }
    ElfPickerModal #elf-hint { height: 1; color: $accent; margin-bottom: 1; }
    ElfPickerModal #elf-row { height: 1; margin-bottom: 1; }
    ElfPickerModal #elf-path { width: 1fr; height: 1; border: none; background: $panel; color: $foreground; padding: 0 1; }
    ElfPickerModal #elf-path:focus { border: none; background: $primary 25%; color: #ffffff; }
    ElfPickerModal #btn-elf-browse { min-width: 10; height: 1; margin-left: 1; padding: 0 1; }
    ElfPickerModal #elf-actions { height: 1; align-horizontal: right; }
    ElfPickerModal #elf-actions Button { min-width: 10; height: 1; margin-left: 1; padding: 0 1; }
    ElfPickerModal Button:focus { background: $primary 35%; color: #ffffff; text-style: bold; }
    """

    def __init__(self, initial_path: str = ""):
        super().__init__()
        self.initial_path = initial_path
        self._browsing = False

    def compose(self):
        with Vertical() as box:
            box.border_title = "Scry // Open ELF | Enter Open / Esc Cancel"
            yield Static("Enter ELF path or click folder icon to browse:", id="elf-hint")
            with Horizontal(id="elf-row"):
                yield Input(self.initial_path, placeholder="Path to .elf firmware...", id="elf-path")
                yield Button("📁 Browse", id="btn-elf-browse")
            with Horizontal(id="elf-actions"):
                yield Button("Open", id="btn-elf-open")
                yield Button("Cancel", id="btn-elf-cancel")

    def on_mount(self):
        self.query_one("#elf-path", Input).focus()

    def _submit(self):
        val = self.query_one("#elf-path", Input).value.strip().strip('"')
        self.dismiss(val if val else None)

    def _browse(self):
        if self._browsing:
            return
        self._browsing = True
        cur = self.query_one("#elf-path", Input).value.strip().strip('"')
        init_dir = None
        if cur:
            p = Path(cur)
            if p.is_dir():
                init_dir = str(p)
            elif p.parent.exists():
                init_dir = str(p.parent)

        def worker():
            try:
                chosen = _pick_elf_windows(init_dir)
            except Exception as exc:
                self.app.call_from_thread(self._browse_done, None, str(exc))
            else:
                self.app.call_from_thread(self._browse_done, chosen, None)

        threading.Thread(target=worker, daemon=True).start()

    def _browse_done(self, chosen: str | None, err: str | None):
        self._browsing = False
        if err:
            self.app._set_status(f"[!] Browse failed: {err}", "#ff5f56")
            return
        if chosen:
            inp = self.query_one("#elf-path", Input)
            inp.value = chosen
            inp.focus()

    def on_input_submitted(self):
        self._submit()

    def on_button_pressed(self, event: Button.Pressed):
        bid = event.button.id
        if bid == "btn-elf-browse":
            self._browse()
        elif bid == "btn-elf-open":
            self._submit()
        elif bid == "btn-elf-cancel":
            self.dismiss(None)

    def on_key(self, event):
        if event.key == "ctrl+v" and _paste_into_input(self.focused):
            event.stop()
            event.prevent_default()
            return
        key = event.key
        if key not in ("up", "down", "left", "right"):
            return
        fid = getattr(self.focused, "id", None)
        if fid == "elf-path":
            if key == "down":
                self.query_one("#btn-elf-open", Button).focus()
            elif key == "up":
                self.query_one("#btn-elf-browse", Button).focus()
            else:
                return
        elif fid == "btn-elf-browse":
            if key == "left":
                self.query_one("#elf-path", Input).focus()
            elif key == "down":
                self.query_one("#btn-elf-open", Button).focus()
            else:
                return
        elif fid == "btn-elf-open":
            if key == "up":
                self.query_one("#elf-path", Input).focus()
            elif key == "right":
                self.query_one("#btn-elf-cancel", Button).focus()
            elif key == "left":
                self.query_one("#btn-elf-browse", Button).focus()
            else:
                return
        elif fid == "btn-elf-cancel":
            if key == "up":
                self.query_one("#btn-elf-browse", Button).focus()
            elif key == "left":
                self.query_one("#btn-elf-open", Button).focus()
            else:
                return
        else:
            return
        event.stop()
        event.prevent_default()


class RecordVarList(DataTable):
    BINDINGS = [
        ("space", "toggle_current", "Toggle"),
        ("enter", "submit_modal", "Start"),
    ]

    def on_key(self, event):
        if not isinstance(self.screen, RecordModal):
            return
        if event.key == "up" and (self.row_count == 0 or self.cursor_row <= 0):
            event.stop()
            event.prevent_default()
            self.screen.query_one("#btn-rec-all", Button).focus()
        elif event.key == "down" and (self.row_count == 0 or self.cursor_row >= self.row_count - 1):
            event.stop()
            event.prevent_default()
            self.screen.query_one("#rec-rate", Input).focus()

    def action_toggle_current(self):
        if isinstance(self.screen, RecordModal):
            self.screen.toggle_row(self.cursor_row)

    def action_submit_modal(self):
        if isinstance(self.screen, RecordModal):
            self.screen._submit()


class RecordModal(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Cancel")]
    DEFAULT_CSS = """
    RecordModal { align: center middle; }
    RecordModal > Vertical { width: 86; max-width: 96%; height: auto; max-height: 92%;
        padding: 1 2; border: ascii $primary; background: $surface; }
    RecordModal #rec-vars-bar { height: 1; margin-bottom: 1; align-vertical: middle; }
    RecordModal #rec-vars-bar Static { width: 1fr; color: $accent; }
    RecordModal #rec-vars-bar Button { min-width: 6; height: 1; margin-left: 1; padding: 0 1; }
    RecordModal #rec-vars { height: 6; border: ascii $secondary;
        background: #0b0d10; margin-bottom: 1; color: $foreground; }
    RecordModal #rec-vars:focus { border: ascii $primary; }
    RecordModal .rec-row { height: 1; margin-bottom: 1; }
    RecordModal .rec-row Static { width: 18; color: $foreground; }
    RecordModal .rec-row Input { width: 1fr; height: 1; border: none; background: $panel; color: $foreground; padding: 0 1; }
    RecordModal .rec-row Input:focus { border: none; background: $primary 25%; color: #ffffff; }
    RecordModal #rec-actions { height: 1; align-horizontal: right; }
    RecordModal #rec-actions Button { min-width: 10; height: 1; margin-left: 1; padding: 0 1; }
    RecordModal Button:focus { background: $primary 35%; color: #ffffff; text-style: bold; }
    """

    def __init__(self, channels: list[str], checked: set[str], default_path: str,
                 rate_hz: float = 50.0, duration_s: float = 10.0):
        super().__init__()
        self.channels = list(channels)
        self.checked = set(checked) if checked else set(channels)
        self.watched_set = set(checked)
        self.default_path = default_path
        self.rate_hz = rate_hz
        self.duration_s = duration_s

    def compose(self):
        with Vertical() as box:
            box.border_title = "Timed Record | Up/Down move / Space toggle / Enter start / Esc cancel"
            with Horizontal(id="rec-vars-bar"):
                yield Static("Select watch variables:")
                yield Button("All", id="btn-rec-all")
                yield Button("Watched", id="btn-rec-watched")
                yield Button("None", id="btn-rec-none")
            table = RecordVarList(id="rec-vars", cursor_type="row", show_header=False)
            table.add_column("VARIABLE", key="var")
            yield table
            with Horizontal(classes="rec-row"):
                yield Static("Rate Hz (0=max)")
                yield Input(f"{self.rate_hz:g}", id="rec-rate")
            with Horizontal(classes="rec-row"):
                yield Static("Duration s (0=inf)")
                yield Input(f"{self.duration_s:g}", id="rec-duration")
            with Horizontal(classes="rec-row"):
                yield Static("Save CSV path")
                yield Input(self.default_path, id="rec-path")
            with Horizontal(id="rec-actions"):
                yield Button("Start", id="btn-rec-start")
                yield Button("Cancel", id="btn-rec-cancel")

    def on_mount(self):
        table = self.query_one("#rec-vars", RecordVarList)
        table.styles.height = min(max(len(self.channels), 1), 8) + 2
        for expr in self.channels:
            table.add_row(self._row_label(expr), key=expr)
        if self.channels:
            table.move_cursor(row=0)
        table.focus()

    def _row_label(self, expr: str) -> Text:
        p = self.app.palette
        txt = Text()
        if expr in self.checked:
            txt.append("[*] ", style=f"bold {p['accent']}")
            txt.append(expr, style=f"bold {p['text']}")
        else:
            txt.append("[ ] ", style=p["dim"])
            txt.append(expr, style=p["dim"])
        return txt

    def _sync_rows(self):
        table = self.query_one("#rec-vars", RecordVarList)
        for expr in self.channels:
            table.update_cell(expr, "var", self._row_label(expr), update_width=True)

    def toggle_row(self, row: int):
        if 0 <= row < len(self.channels):
            expr = self.channels[row]
            if expr in self.checked:
                self.checked.discard(expr)
            else:
                self.checked.add(expr)
            table = self.query_one("#rec-vars", RecordVarList)
            table.update_cell(expr, "var", self._row_label(expr), update_width=True)

    def on_data_table_row_selected(self, event: DataTable.RowSelected):
        if event.data_table.id == "rec-vars":
            self.toggle_row(event.cursor_row)

    def on_key(self, event):
        if event.key == "ctrl+v" and _paste_into_input(self.focused):
            event.stop()
            event.prevent_default()
            return
        key = event.key
        if key not in ("up", "down", "left", "right"):
            return
        fid = getattr(self.focused, "id", None)
        top_btns = ("btn-rec-all", "btn-rec-watched", "btn-rec-none")
        bot_btns = ("btn-rec-start", "btn-rec-cancel")
        inputs = ("rec-rate", "rec-duration", "rec-path")
        table = self.query_one("#rec-vars", RecordVarList)

        if fid in top_btns:
            idx = top_btns.index(fid)
            if key == "left" and idx > 0:
                self.query_one(f"#{top_btns[idx - 1]}", Button).focus()
            elif key == "right" and idx < len(top_btns) - 1:
                self.query_one(f"#{top_btns[idx + 1]}", Button).focus()
            elif key == "down":
                if self.channels:
                    table.move_cursor(row=0)
                table.focus()
            else:
                return
        elif fid in inputs:
            idx = inputs.index(fid)
            if key == "up":
                if idx == 0:
                    if self.channels:
                        table.move_cursor(row=len(self.channels) - 1)
                    table.focus()
                else:
                    self.query_one(f"#{inputs[idx - 1]}", Input).focus()
            elif key == "down":
                if idx < len(inputs) - 1:
                    self.query_one(f"#{inputs[idx + 1]}", Input).focus()
                else:
                    self.query_one("#btn-rec-start", Button).focus()
            else:
                return
        elif fid in bot_btns:
            idx = bot_btns.index(fid)
            if key == "left" and idx > 0:
                self.query_one(f"#{bot_btns[idx - 1]}", Button).focus()
            elif key == "right" and idx < len(bot_btns) - 1:
                self.query_one(f"#{bot_btns[idx + 1]}", Button).focus()
            elif key == "up":
                self.query_one("#rec-path", Input).focus()
            else:
                return
        else:
            return
        event.stop()
        event.prevent_default()

    def _submit(self):
        selected = [expr for expr in self.channels if expr in self.checked]
        self.dismiss({
            "expressions": selected,
            "rate": self.query_one("#rec-rate", Input).value.strip(),
            "duration": self.query_one("#rec-duration", Input).value.strip(),
            "path": self.query_one("#rec-path", Input).value.strip(),
        })

    def on_input_submitted(self):
        self._submit()

    def on_button_pressed(self, event: Button.Pressed):
        bid = event.button.id
        if bid == "btn-rec-start":
            self._submit()
        elif bid == "btn-rec-cancel":
            self.dismiss(None)
        elif bid == "btn-rec-all":
            self.checked = set(self.channels)
            self._sync_rows()
        elif bid == "btn-rec-watched":
            self.checked = set(self.watched_set)
            self._sync_rows()
        elif bid == "btn-rec-none":
            self.checked.clear()
            self._sync_rows()


class OcdAsciiApp(App):
    """High-density ASCII-art retro-instrument TUI workbench for Scry."""

    CSS = """
    Screen {
        background: #080a0c;
        color: $foreground;
    }

    #top-strip {
        height: 1;
        background: $panel;
        color: $primary;
        padding: 0 1;
        dock: top;
    }

    #main-split {
        height: 1fr;
        margin: 0 1;
    }

    #left-pane {
        width: 36%;

        height: 1fr;
        border: ascii $secondary;
        border-title-color: $accent;
        border-title-style: bold;
        background: #0b0d10;
        padding: 0 1;
        margin-right: 1;
    }

    #left-pane:focus-within {
        border: ascii $primary;
        border-title-color: $primary;
    }

    #left-pane.collapsed {
        display: none;
    }

    #symbol-filter {
        height: 1;
        margin: 0 0 1 0;
        padding: 0 1;
        background: $panel;
        border: none;
        color: $primary;
    }

    #symbol-filter:focus {
        background: $primary 25%;
        color: #ffffff;
    }

    #symbol-tree {
        height: 1fr;
        background: #0b0d10;
        color: $foreground;
        overflow-x: auto;
        scrollbar-size: 1 1;
        scrollbar-color: $secondary;
        scrollbar-color-hover: $primary;
    }

    Tree > .tree--cursor {
        background: $primary 30%;
        color: $primary;
        text-style: bold;
    }

    #right-pane {
        width: 1fr;
        height: 1fr;
    }

    #work-tabs {
        height: 1fr;
        border: ascii $secondary;
        border-title-color: $accent;
        border-title-style: bold;
        background: #0b0d10;
    }

    #work-tabs:focus-within {
        border: ascii $primary;
        border-title-color: $primary;
    }

    ContentSwitcher {
        height: 1fr;
    }

    TabPane {
        padding: 0 1;
        height: 1fr;
    }

    Tabs {
        background: $panel;
        height: 2;
    }

    Tab {
        color: $secondary;
        background: $panel;
        height: 1;
        padding: 0 2;
    }

    Tab.-active {
        color: $primary;
        text-style: bold;
    }

    Underline > .underline--bar {
        color: $primary;
        background: $primary 20%;
    }

    #watch-toolbar {
        height: 1;
        margin-bottom: 1;
        align-vertical: middle;
    }

    #watch-toolbar Button {
        min-width: 6;
        margin-left: 0;
        margin-right: 1;
    }

    #watch-table {
        height: 1fr;
        background: #0b0d10;
        color: $foreground;
    }

    DataTable > .datatable--header {
        background: $panel;
        color: $primary;
        text-style: bold;
    }

    DataTable > .datatable--cursor {
        background: $primary 25%;
        color: #ffffff;
        text-style: bold;
    }

    DataTable > .datatable--even-row {
        background: $primary 6%;
    }

    #cli-preview {
        padding: 1;
        color: $foreground;
        background: #07080a;
        height: 1fr;
    }

    #inspector-pane {
        height: 5;
        border: ascii $secondary;
        border-title-color: $accent;
        border-title-style: bold;
        background: #0b0d10;
        padding: 0 1;
    }

    #inspector-detail {
        height: 2;
        color: $foreground;
    }

    #action-bar {
        height: 1;
        align-vertical: middle;
    }

    #status-label {
        width: 1fr;
        color: $primary;
    }

    #count-input {
        width: 8;
        height: 1;
        padding: 0 1;
        background: $panel;
        border: none;
        color: $primary;
        margin-right: 1;
    }

    Button {
        min-width: 9;
        height: 1;
        margin-left: 1;
        padding: 0 1;
        background: $panel;
        color: $foreground;
        border: none;
    }

    Button:hover {
        background: $primary 30%;
        color: #ffffff;
    }

    Button#btn-watch.running,
    Button#btn-timed-rec.running {
        background: $primary 30%;
        color: $primary;
        text-style: bold;
    }

    #message { height: 1; dock: bottom; background: $panel; }
    Screen.narrow Button { min-width: 4; width: auto; padding: 0; }
    Screen.narrow #count-input { width: 6; padding: 0; margin-right: 0; }
    Screen.narrow Tab { padding: 0 1; }
    Screen.narrow #inspector-pane { padding: 0; }
    Screen.narrow TabPane { padding: 0; }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("slash", "focus_filter", "Filter"),
        Binding("f2", "open_elf", "ELF"),
        Binding("f3", "load_preset", "Load"),
        Binding("f4", "configure", "Setup"),
        Binding("f5", "timed_record", "TimedRec"),
        Binding("v", "timed_record", "TimedRec", show=False),
        Binding("a", "add", "Add"),
        Binding("p", "pin", "Pin"),
        Binding("r", "reset(False)", "Reset"),
        Binding("R,shift+r", "reset(True)", "Reset all"),
        Binding("b", "bar", "Bar"),
        Binding("o", "open_wave", "HTML"),
        Binding("d", "disconnect", "Disconnect"),
        Binding("escape", "cancel_capture", "Cancel"),
        Binding("w", "toggle_watch", "Watch"),
        Binding("W,shift+w", "toggle_watch_all", "Pause", show=False),
        Binding("c", "record_capture", "Record"),
        Binding("y", "copy_cli", "Copy CLI"),
        Binding("t", "cycle_theme", "Theme"),
        Binding("[", "shrink_left", "Narrow"),
        Binding("]", "widen_left", "Widen"),
        Binding("=", "auto_left", "AutoW"),
        Binding("s", "toggle_left", "Symbols"),
        Binding("ctrl+b", "toggle_left", "Symbols", show=False),
        Binding("ctrl+s", "save_preset", "Save", priority=True),
        Binding("delete", "remove_watch", "Remove"),
    ]

    def __init__(self, base: Request, folder: Path, demo: bool = False,
                 theme_key: str = "amber", pick_elf: bool = False):
        super().__init__()
        self.base = base
        self.folder = folder
        self.demo = demo
        self.pick_elf = pick_elf
        self.theme_keys = list(THEMES.keys())
        self.theme_idx = self.theme_keys.index(theme_key) if theme_key in THEMES else 0
        self.fw = None
        self.names: list[str] = []
        self.selected: list[str] = []
        self.watched: set[str] = set()
        self.meta: dict[str, dict] = {}
        self.history: dict[str, deque] = {}
        self.watching = False
        self.capturing = False
        self.recording = False
        self._rec_rate = 50.0
        self._rec_duration = 10.0
        self._rec_dir = Path.cwd()
        self._pending_record = None
        self.wave_path: Path | None = None
        self.session = Session(base, DemoBackend if demo else None)
        self.pool = ThreadPoolExecutor(1)
        self._timer = None
        self._active_expr: str | None = None
        self._manual_left_width = False
        self._left_collapsed = False
        self._width = 0
        self.pinned = self.trend = self.auto_open = self.loading = False
        self.rate = 10
        self.job = self.pending = self.command = None
        self.connected = False
        self._status = ("F2 Open ELF", None)
        self._preview_request = None
        for key, colors in THEMES.items():
            self.register_theme(Theme("ocd-" + key, primary=colors["accent"],
                                      secondary=colors["dim"], foreground=colors["text"],
                                      accent=colors["ok"], surface="#0b0d10",
                                      panel={"amber":"#221b0c", "cyan":"#092329",
                                             "phosphor":"#0d240e"}[key]))
        self.theme = "ocd-" + self.theme_keys[self.theme_idx]

    @property
    def palette(self) -> dict[str, str]:
        return THEMES[self.theme_keys[self.theme_idx]]

    def compose(self) -> ComposeResult:
        yield Static("", id="top-strip")
        with Horizontal(id="main-split"):
            with Vertical(id="left-pane") as left:
                left.border_title = "== SYMBOLS =="
                yield Filter(placeholder="/ filter symbols...", id="symbol-filter")
                tree = SymbolTree("ELF", id="symbol-tree")
                tree.show_root = False
                yield tree
            with Vertical(id="right-pane"):
                with TabbedContent(id="work-tabs") as tabs:
                    tabs.border_title = "== WORKSPACE =="
                    with TabPane("LIVE WATCH", id="tab-watch"):
                        with Horizontal(id="watch-toolbar"):
                            yield Button("Space:Watch", id="btn-row-watch")
                            yield Button("K:Up", id="btn-row-up")
                            yield Button("J:Down", id="btn-row-down")
                            yield Button("X:Del", id="btn-row-del")
                            yield Button("F5:Rec", id="btn-timed-rec")
                        table = WatchTable(id="watch-table", cursor_type="row", zebra_stripes=True)
                        table.add_columns("CHANNEL", "VALUE", "BAR", "TYPE", "ADDR", "HEX", "MIN..MAX", "PP")
                        yield table
                    with TabPane("AI CLI EXPORT", id="tab-cli"):
                        yield Static("Select scalar channels to generate CLI commands.", id="cli-preview")
                with Vertical(id="inspector-pane") as insp:
                    insp.border_title = "== INSPECTOR & TELEMETRY =="
                    self.inspector_detail = Static("> Select a symbol or watch row to inspect.", id="inspector-detail")
                    yield self.inspector_detail
                    with Horizontal(id="action-bar"):
                        yield Static("[*] READY", id="status-label")
                        yield Input(value=str(self.base.count), placeholder="N", id="count-input")
                        yield Button("S:<<", id="btn-symbols")
                        yield Button("W:Watch", id="btn-watch")
                        yield Button("C:Rec", id="btn-record")
                        yield Button("Y:CLI", id="btn-copy")
                        yield Button("T:Theme", id="btn-theme")
        yield Static("", id="message", markup=False)

    def _detect_default_elf(self) -> tuple[str, tuple, int | None]:
        recent_elf, recent_ch, recent_cnt = "", (), None
        recent = self.folder / "recent.json"
        if recent.exists():
            try:
                recent_elf, recent_ch, recent_cnt = presets.load(recent)
            except Exception:
                pass
        for pattern in ("build/Debug/*.elf", "build/*.elf"):
            found = sorted(Path.cwd().glob(pattern))
            if len(found) == 1:
                cand = str(found[0].resolve())
                if recent_elf and Path(recent_elf).resolve() == Path(cand):
                    return cand, tuple(recent_ch), recent_cnt
                return cand, (), None
        return recent_elf, tuple(recent_ch), recent_cnt

    def on_mount(self) -> None:
        self.default_screen.set_class(self.size.width < 100, "narrow")
        self.set_interval(.04, self._pump)
        self._set_status(*self._status)
        self._refresh_top_strip()
        if self.base.elf:
            if self.demo and Path(self.base.elf) == DEMO_ELF:
                self.load_elf(self.base.elf, CHANNELS)
            else:
                self.load_elf(self.base.elf)
        elif self.pick_elf:
            suggested, recent_ch, recent_cnt = self._detect_default_elf()
            self.action_open_elf(
                initial_path=suggested,
                recent_match=(suggested, recent_ch, recent_cnt),
                exit_on_cancel=True,
            )
        else:
            recent = self.folder / "recent.json"
            if recent.exists():
                try:
                    elf, channels, count = presets.load(recent)
                    self.load_elf(elf, channels, count)
                except Exception as exc:
                    self._set_status(f"[!] Recent load failed: {exc}", "#ff5f56")

    def on_unmount(self) -> None:
        self.watching = False
        if self._timer:
            self._timer.stop()
        self.session.cancel.set()
        try:
            self.pool.submit(self.session.close).result(timeout=2)
        except Exception:
            pass
        self.pool.shutdown(wait=False)

    def _active_watch_exprs(self) -> list[str]:
        return [expr for expr in self.selected if expr in self.watched]

    def _plan_summary(self) -> str:
        active = self._active_watch_exprs()
        if not active or self.fw is None:
            return f"0 blk (0/{len(self.selected)})" if self.selected else "0 blk"
        try:
            req = replace(self.base, expressions=tuple(active))
            sampler = make_sampler(req, channels(req, self.fw))
            if sampler.static is None:
                return f"{len(active)} dyn"
            requests = sampler.static[1]
            return f"{len(requests)} blk ({sum(size for _, size in requests)}B)"
        except Exception:
            return "-"

    def _refresh_top_strip(self) -> None:
        p = self.palette
        mode = "DEMO" if self.demo else f"{self.base.backend.upper()} {self.base.speed}kHz"
        elf_name = Path(self.base.elf).name if self.base.elf else "<none>"
        syms = f"{len(self.names):,}" if self.names else "--"
        state = f"WATCH {self.rate}Hz" if self.watching else (
            "RECORDING" if self.recording else ("CAPTURING" if self.capturing else "IDLE")
        )
        state += " ONLINE" if self.connected else " OFFLINE"
        txt = Text()
        txt.append(f"== SCRY [{state}] ", style=f"bold {p['accent']}")
        txt.append(":: ", style=p["dim"])
        txt.append(mode, style=f"bold {p['text']}")
        txt.append(" | ELF: ", style=p["dim"])
        txt.append(f"{elf_name} ({syms})", style=p["text"])
        txt.append(" | SWD: ", style=p["dim"])
        txt.append(self._plan_summary(), style=p["type"])
        txt.append(f" | {p['name']} ==", style=p["dim"])
        self.query_one("#top-strip", Static).update(txt)

    def _set_status(self, text: str, color: str | None = None) -> None:
        self._status = text, color
        line = Text(text, style=color or self.palette["accent"], overflow="ellipsis", no_wrap=True)
        hints = "   / Find  S Syms  F5 Rec  F2 ELF  F3 Load  F4 Setup  A Add  Q Quit"
        line.append(hints[:max(0, self.size.width - line.cell_len)], style=self.palette["type"])
        self.query_one("#message", Static).update(line)
        self.query_one("#status-label", Static).update(Text("COUNT", style=self.palette["accent"]))

    def _fit_left_width(self) -> None:
        if self._left_collapsed:
            return
        left = self.query_one("#left-pane")
        limit = max(14, min(72, self.size.width - 54, int(self.size.width * .46)))
        if not self._manual_left_width:
            def measure(node, depth=0):
                for child in node.children:
                    yield cell_len(child.label.plain) + depth * 3 + 6
                    if child.is_expanded:
                        yield from measure(child, depth + 1)
            desired = max(measure(self.query_one(SymbolTree).root), default=28)
            self._width = max(self._width, min(limit, desired))
        left.styles.width = min(limit, max(18, self._width))

    def _set_left_collapsed(self, collapsed: bool, focus_tree: bool = True) -> None:
        if self._left_collapsed == collapsed:
            return
        self._left_collapsed = collapsed
        left = self.query_one("#left-pane")
        left.set_class(collapsed, "collapsed")
        btn = self.query_one("#btn-symbols", Button)
        btn.label = "S:>>" if collapsed else "S:<<"
        if collapsed:
            if self.focused in (self.query_one("#symbol-tree", SymbolTree),
                                self.query_one("#symbol-filter", Input)):
                self.query_one("#watch-table", DataTable).focus()
            self._set_status("[*] Symbols hidden (press S to show)")
        else:
            self._fit_left_width()
            if focus_tree:
                self.query_one("#symbol-tree", SymbolTree).focus()
            self._set_status("[*] Symbols shown")

    def action_toggle_left(self) -> None:
        self._set_left_collapsed(not self._left_collapsed)

    def on_resize(self):
        if self.is_mounted and self.query(SymbolTree):
            self.default_screen.set_class(self.size.width < 100, "narrow")
            self._fit_left_width()

    def _resize_left(self, delta):
        if self._left_collapsed:
            self._set_left_collapsed(False, focus_tree=False)
        self._manual_left_width = True
        self._width = self.query_one("#left-pane").outer_size.width + delta
        self._fit_left_width()

    def action_shrink_left(self):
        self._resize_left(-5)

    def action_widen_left(self):
        self._resize_left(5)

    def action_auto_left(self) -> None:
        if self._left_collapsed:
            self._set_left_collapsed(False, focus_tree=False)
        self._manual_left_width = False
        self._width = 0
        self._fit_left_width()
        self._set_status("[*] Left pane auto-width ON")

    def action_cycle_theme(self) -> None:
        self.theme_idx = (self.theme_idx + 1) % len(self.theme_keys)
        self.theme = "ocd-" + self.theme_keys[self.theme_idx]
        self._sync_tree()
        self._refresh_top_strip()
        self._refresh_watch_table()
        self._refresh_cli_preview()
        self._set_status(*self._status)

    def _sync_tree(self):
        selected = set(self.selected)
        def visit(parent):
            for child in parent.children:
                child.set_label(_node_text(self.fw, child.data, selected, self.palette, child.is_expanded))
                visit(child)
        visit(self.query_one(SymbolTree).root)

    def load_elf(self, path, channels=(), count=None):
        if self.loading or self.capturing or self.recording:
            return
        self.action_disconnect()
        self.loading = True
        self._set_status(f"[~] Indexing {path}")
        path = str(Path(path).resolve())
        self._queue("elf", (path, channels, count), firmware, path)

    def _install(self, fw, path, channels, count):
        self.fw, self.names = fw, sorted(fw.variables)
        self.base = replace(self.base, elf=path, count=count or self.base.count)
        self.history.clear()
        self.meta.clear()
        self.selected.clear()
        self.watched.clear()
        self.pinned = False
        self._active_expr = self.wave_path = None
        self.inspector_detail.update("Select a symbol")
        missing = []
        for expr in channels:
            try:
                live_plan(fw, expr)
                self.selected.append(expr)
            except ValueError:
                missing.append(expr)
        self.query_one("#symbol-filter", Input).value = ""
        self.query_one("#count-input", Input).value = str(self.base.count)
        autoplay = self.demo and Path(path) == DEMO_ELF and tuple(channels) == CHANNELS
        if autoplay:
            self.watched.update(self.selected)
        self._after_elf_loaded()
        tree = self.query_one(SymbolTree)
        tree.focus()
        if tree.root.children:
            tree.move_cursor(tree.root.children[0])
        if autoplay and self.selected:
            tree.root.children[0].expand()
            self.action_toggle_watch_all()
        if missing:
            self._set_status("[!] Unavailable: " + ", ".join(missing), "#ff5f56")
        if not self.demo:
            presets.save(self.folder / "recent.json", path, self.selected, self.base.count)

    def _after_elf_loaded(self) -> None:
        left = self.query_one("#left-pane", Vertical)
        left.border_title = f"== SYMBOLS ({len(self.names):,}) =="
        self._refresh_top_strip()
        self._rebuild_tree("")
        self._refresh_watch_table()
        self._refresh_cli_preview()
        self._set_status(f"[*] READY ({len(self.names):,} syms)")

    def _ensure_meta(self, expr: str) -> dict:
        if expr not in self.meta and self.fw is not None:
            try:
                self.meta[expr] = self.fw.inspect(expr)
            except Exception:
                self.meta[expr] = {"type": "?", "address": "-", "offset": 0, "bytes": 0}
        return self.meta.get(expr, {"type": "?", "address": "-", "offset": 0, "bytes": 0})

    def _rebuild_tree(self, query: str) -> None:
        tree = self.query_one("#symbol-tree", Tree)
        tree.clear()
        if self.fw is None:
            return
        sel = set(self.selected)
        matches = search(self.names, query)[:250]
        for sym in matches:
            node = Node(sym)
            _, expandable = _short_type(self.fw, node)
            tree.root.add(_node_text(self.fw, node, sel, self.palette), data=node, allow_expand=expandable)
        self._fit_left_width()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "symbol-filter":
            self._rebuild_tree(event.value)
        elif event.input.id == "count-input":
            self._refresh_cli_preview()

    def on_tree_node_expanded(self, event: Tree.NodeExpanded) -> None:
        t_node = event.node
        data = t_node.data
        if isinstance(data, Node) and self.fw:
            t_node.set_label(_node_text(self.fw, data, set(self.selected), self.palette, True))
        if not isinstance(data, Node) or self.fw is None or t_node.children:
            return
        sel = set(self.selected)
        try:
            kids = children(self.fw, data)
        except Exception as exc:
            self._set_status(f"[!] {exc}", "#ff5f56")
            return
        for kid in kids:
            _, expandable = _short_type(self.fw, kid)
            t_node.add(_node_text(self.fw, kid, sel, self.palette), data=kid, allow_expand=expandable)
        self._fit_left_width()

    def on_tree_node_collapsed(self, event: Tree.NodeCollapsed) -> None:
        if event.node.data:
            event.node.set_label(_node_text(self.fw, event.node.data, set(self.selected), self.palette))

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        data = event.node.data
        if isinstance(data, Node) and self.fw is not None and event.control.has_focus:
            self._update_inspector(data.path)

    def _update_inspector(self, expr: str) -> None:
        if self.pinned and expr != self._active_expr:
            return
        self._active_expr = expr
        info = self._ensure_meta(expr)
        p = self.palette
        vals = [v for v in self.history.get(expr, ()) if v is not None and math.isfinite(v)]
        tmap = {
            "uint8_t": "u8", "uint16_t": "u16", "uint32_t": "u32",
            "int8_t": "i8", "int16_t": "i16", "int32_t": "i32",
            "fp32": "f32", "float": "f32", "double": "f64",
        }
        tshort = tmap.get(str(info.get("type", "?")), str(info.get("type", "?")))
        hex_s = _fmt_hex(vals[-1], tshort) if vals else "-"
        stats_s = (
            f"N={len(vals)}  MEAN={sum(vals)/len(vals):.4g}  PP={max(vals)-min(vals):.4g}"
            if vals else "N=0  (press W to watch)"
        )
        txt = Text()
        txt.append("> PIN: " if self.pinned else "> PATH: ", style=p["dim"])
        txt.append(expr, style=f"bold {p['text']}")
        txt.append(" | ADDR: ", style=p["dim"])
        txt.append(f"{info.get('address', '-')} (+{info.get('offset', 0)}B)", style=f"bold {p['accent']}")
        txt.append(" | TYPE: ", style=p["dim"])
        txt.append(f"{info.get('type', '?')} ({info.get('bytes', 0)}B)\n", style=p["type"])
        txt.append("> STAT: ", style=p["dim"])
        txt.append(stats_s, style=p["text"])
        txt.append(" | HEX: ", style=p["dim"])
        txt.append(hex_s, style=p["accent"])
        txt.append(" | SWD PLAN: ", style=p["dim"])
        txt.append(self._plan_summary(), style=p["type"])
        if self.size.width < 100:
            txt = Text(("PIN " if self.pinned else "> ") + expr + "\n" + stats_s,
                       style=p["text"], no_wrap=True, overflow="ellipsis")
        self.inspector_detail.update(txt)

    def action_focus_filter(self) -> None:
        if self._left_collapsed:
            self._set_left_collapsed(False, focus_tree=False)
        self.query_one("#symbol-filter", Input).focus()

    def action_focus_watch(self) -> None:
        tabs = self.query_one("#work-tabs", TabbedContent)
        if tabs.active != "tab-watch":
            tabs.active = "tab-watch"
        self.query_one("#watch-table", DataTable).focus()

    def action_focus_symbols(self) -> None:
        if self._left_collapsed:
            self._set_left_collapsed(False, focus_tree=True)
            return
        self.query_one("#symbol-tree", SymbolTree).focus()

    def action_toggle_channel(self) -> None:
        tree = self.query_one("#symbol-tree", Tree)
        t_node = tree.cursor_node
        if not t_node or not isinstance(t_node.data, Node) or self.fw is None:
            return
        data = t_node.data
        if self.capturing or self.recording or self.loading:
            return
        _, expandable = _short_type(self.fw, data)
        if expandable:
            t_node.toggle()
            return
        try:
            live_plan(self.fw, data.path)
        except Exception as exc:
            self._set_status(f"[!] Cannot watch: {exc}", "#ff5f56")
            return
        if data.path in self.selected:
            self.selected.remove(data.path)
            self.watched.discard(data.path)
            self.history.pop(data.path, None)
        else:
            self.selected.append(data.path)
            self._ensure_meta(data.path)
        t_node.set_label(_node_text(self.fw, data, set(self.selected), self.palette))
        self._refresh_watch_table()
        self._refresh_cli_preview()
        self._refresh_top_strip()
        self._update_inspector(data.path)

    def _current_watch_row(self, require_focus: bool = True) -> int | None:
        table = self.query_one("#watch-table", DataTable)
        if (self.capturing or self.recording or self.loading
                or self.query_one(TabbedContent).active != "tab-watch"):
            return None
        if require_focus and self.focused is not table:
            return None
        if not self.selected or table.cursor_row < 0 or table.cursor_row >= len(self.selected):
            return None
        return table.cursor_row

    def action_toggle_row_watch(self, from_button: bool = False) -> None:
        row = self._current_watch_row(require_focus=not from_button)
        if row is None or not self.fw:
            return
        expr = self.selected[row]
        if expr in self.watched:
            self.watched.discard(expr)
            if not self._active_watch_exprs() and self.watching:
                self._watch(False)
            self._set_status(f"[*] Watch OFF: {expr}")
        else:
            self.watched.add(expr)
            if not self.watching:
                self._watch(True)
            self._poll_once()
            self._set_status(f"[*] Watch ON: {expr}")
        self._refresh_watch_table()
        self._refresh_cli_preview()
        self._refresh_top_strip()

    def action_move_watch(self, delta: int, from_button: bool = False) -> None:
        row = self._current_watch_row(require_focus=not from_button)
        if row is None:
            return
        new_row = row + delta
        if new_row < 0 or new_row >= len(self.selected):
            return
        self.selected[row], self.selected[new_row] = self.selected[new_row], self.selected[row]
        self._refresh_watch_table(target_row=new_row)
        self._refresh_cli_preview()

    def action_remove_watch(self, from_button: bool = False) -> None:
        row = self._current_watch_row(require_focus=not from_button)
        if row is None:
            return
        expr = self.selected.pop(row)
        self.watched.discard(expr)
        self.history.pop(expr, None)
        self._sync_tree()
        self._refresh_watch_table()
        self._refresh_cli_preview()
        self._refresh_top_strip()

    def _refresh_watch_table(self, target_row: int | None = None) -> None:
        table = self.query_one("#watch-table", DataTable)
        active = self._active_watch_exprs()
        if not active and self.watching:
            self._watch(False)
        prev_row = table.cursor_row if target_row is None else target_row
        rebuild = [key.value for key in table.rows] != self.selected
        if rebuild:
            table.clear()
        tmap = {
            "uint8_t": "u8", "uint16_t": "u16", "uint32_t": "u32",
            "int8_t": "i8", "int16_t": "i16", "int32_t": "i32",
            "fp32": "f32", "float": "f32", "double": "f64",
        }
        p = self.palette
        for expr in self.selected:
            info = self._ensure_meta(expr)
            vals = list(self.history.get(expr, ()))
            valid = [v for v in vals if v is not None and math.isfinite(v)]
            tstr = tmap.get(str(info.get("type", "?")), str(info.get("type", "?")))
            if valid and vals[-1] is not None:
                cur_s = f"{vals[-1]:.5g}"
                span_s = f"{min(valid):.4g}..{max(valid):.4g}"
                pp_s = f"{max(valid) - min(valid):.3g}"
                hex_s = _fmt_hex(vals[-1], tstr)
            else:
                cur_s = span_s = pp_s = hex_s = "-"
            is_on = expr in self.watched
            ch_txt = Text()
            if is_on:
                ch_txt.append("[*] ", style=f"bold {p['accent']}")
                ch_txt.append(expr, style=f"bold {p['text']}")
            else:
                ch_txt.append("[ ] ", style=p["dim"])
                ch_txt.append(expr, style=p["dim"])
            changed = is_on and len(vals) > 1 and vals[-1] != vals[-2]
            value = Text(cur_s + ("*" if changed else ""), style=p["ok"] if changed else ("" if is_on else p["dim"]))
            row = (ch_txt, value, _ascii_meter(vals, trend=self.trend), tstr,
                   str(info.get("address", "-")), hex_s, span_s, pp_s)
            if rebuild:
                table.add_row(*row, key=expr)
            else:
                for col, item in zip(table.columns, row):
                    table.update_cell(expr, col, item, update_width=True)
        if rebuild and self.selected:
            table.move_cursor(row=max(0, min(prev_row, len(self.selected) - 1)))
        tabs = self.query_one("#work-tabs", TabbedContent)
        tabs.border_title = f"== WORKSPACE ({len(active)}/{len(self.selected)} WATCH | {self._plan_summary()}) =="
        if self._active_expr:
            self._update_inspector(self._active_expr)

    def _build_request(self, capture: bool = False, active_only: bool = False) -> Request:
        count_txt = self.query_one("#count-input", Input).value.strip()
        if not count_txt.isascii() or not count_txt.isdecimal() or len(count_txt) > 10 or int(count_txt) < 1:
            raise ValueError("Count must be a positive integer (1-10 digits)")
        count = int(count_txt)
        exprs = self._active_watch_exprs() if active_only else (self._active_watch_exprs() or self.selected)
        req = replace(self.base, expressions=tuple(exprs), count=count, json=True)
        if not capture:
            return replace(req, action="read", burst=1)
        stem = Path.cwd() / datetime.now().strftime("capture_%Y%m%d_%H%M%S_%f")
        return replace(req, action="capture", csv=str(stem.with_suffix(".csv")), wave=str(stem.with_suffix(".html")))

    def _refresh_cli_preview(self) -> None:
        preview = self.query_one("#cli-preview", Static)
        self.command = None
        if self._status[0].startswith("[!] Count"):
            self._set_status("READY")
        try:
            read = self._build_request()
        except ValueError as exc:
            preview.update(str(exc))
            self._set_status(f"[!] {exc}", "#ff5f56")
            return
        if not self.selected or not self.base.elf:
            preview.update("> Select scalar channels in SYMBOLS (Space) to generate AI CLI commands.")
            return
        if self.demo:
            self.command = "scry demo"
            preview.update("Synthetic data only. Restart offline with: scry demo")
            return
        prefix = [sys.executable, "-m", "scry"]
        read_cmd = powershell([*prefix, *export_argv(read)])
        candidate = self._build_request(True)
        old = self._preview_request
        if old is None or replace(candidate, csv=old.csv, wave=old.wave) != old:
            self._preview_request = candidate
        self.command = cap_cmd = powershell([*prefix, *export_argv(self._preview_request)])
        p = self.palette
        txt = Text()
        txt.append("# --- SINGLE READ ---\n", style=p["dim"])
        txt.append(read_cmd + "\n\n", style=p["text"])
        txt.append("# --- HIGH-SPEED CAPTURE + HTML ---\n", style=p["dim"])
        txt.append(cap_cmd + "\n", style=p["accent"])
        preview.update(txt)

    def _watch(self, enabled):
        self.watching = enabled
        if self._timer:
            self._timer.stop()
            self._timer = None
        btn = self.query_one("#btn-watch", Button)
        btn.set_class(enabled, "running")
        btn.label = "W:Stop" if enabled else "W:Watch"
        if enabled:
            self._timer = self.set_interval(1 / self.rate, self._poll_once)
        self._refresh_top_strip()

    def action_toggle_watch(self):
        if self.loading or self.capturing or self.recording:
            return
        if not self.selected or not self.fw:
            self._set_status("[!] Select a scalar first")
            return
        table = self.query_one("#watch-table", DataTable)
        if self.focused is table and self.query_one(TabbedContent).active == "tab-watch":
            self.action_toggle_row_watch()
            return
        self.action_toggle_watch_all()

    def action_toggle_watch_all(self):
        if self.loading or self.capturing or self.recording:
            return
        if not self.selected or not self.fw:
            self._set_status("[!] Select a scalar first")
            return
        if not self.watching and not self._active_watch_exprs():
            table = self.query_one("#watch-table", DataTable)
            idx = table.cursor_row if 0 <= table.cursor_row < len(self.selected) else 0
            self.watched.add(self.selected[idx])
            self._refresh_watch_table()
            self._refresh_cli_preview()
        self._watch(not self.watching)
        self._set_status(f"WATCH {self.rate}Hz ({len(self._active_watch_exprs())}/{len(self.selected)})" if self.watching else "PAUSED")
        self._poll_once()

    def _queue(self, kind, data, func, *args):
        # Only the UI thread changes job state. All I/O (including close) is FIFO.
        self.job = kind, data, self.pool.submit(func, *args)

    def action_disconnect(self):
        if self.capturing or self.recording or self.loading:
            return
        self.connected = False
        self._watch(False)
        self._queue("close", None, self.session.close)
        self._set_status("DISCONNECTED")

    def _poll_once(self):
        if self.job or not self.watching or self.capturing or self.recording:
            return
        if not self._active_watch_exprs():
            self._watch(False)
            return
        try:
            req = self._build_request(active_only=True)
        except ValueError as exc:
            self._watch(False)
            self._set_status(f"[!] {exc}", "#ff5f56")
            return
        self._queue("read", req, self.session.execute, req, self.fw)

    def _pump(self):
        if not self.job:
            return
        kind, data, future = self.job
        if not future.done():
            if kind == "capture":
                count = getattr(self.session, "stats", {}).get("samples", 0)
                self._set_status(f"REC {count}/{data.count}  {100*count/data.count:.1f}%  Esc cancel")
            elif kind == "record":
                st = getattr(self.session, "stats", {})
                count = st.get("samples", 0)
                elapsed = st.get("elapsed", 0.0)
                latest = st.get("latest")
                if latest and st.get("samples") != getattr(self, "_last_rec_shown", -1):
                    self._last_rec_shown = count
                    for key, val in latest.items():
                        if key in self.selected:
                            self.history.setdefault(key, deque(maxlen=120)).append(val)
                    self._refresh_watch_table()
                dur = data["duration"]
                if dur > 0:
                    pct = min(100.0, 100.0 * elapsed / dur)
                    self._set_status(f"REC {count} frames | {elapsed:.1f}s/{dur:g}s ({pct:.0f}%) | Esc/F5 stop & save")
                else:
                    self._set_status(f"REC {count} frames | {elapsed:.1f}s | Esc/F5 stop & save")
            return
        self.job = None
        try:
            result = future.result()
            if kind == "elf":
                self.loading = False
                self._install(result, *data)
                return
            if kind == "close":
                return
            self.connected = True
            if kind == "read":
                for key, val in result["values"].items():
                    if key in self.selected:
                        self.history.setdefault(key, deque(maxlen=120)).append(val)
                self._refresh_watch_table()
                self._refresh_top_strip()
                if self.pending:
                    self._start_capture()
                elif self._pending_record:
                    self._start_timed_record()
            elif kind == "capture":
                self.capturing = False
                self.wave_path = Path(data.wave)
                self._watch(self.resume)
                self._set_status(f"[+] {result['samples']} frames | O HTML | {data.csv}")
                if self.auto_open:
                    self.action_open_wave()
            elif kind == "record":
                self.session.cancel.clear()
                self._last_rec_shown = -1
                self._set_recording_ui(False)
                if result.get("wave"):
                    self.wave_path = Path(result["wave"])
                should_watch = self.resume or bool(self._active_watch_exprs())
                self._watch(should_watch)
                if should_watch:
                    self._poll_once()
                tag = "Stopped early, saved" if result.get("early") else "Saved"
                extra = " | O HTML" if result.get("wave") else ""
                self._set_status(
                    f"[+] {tag} {result['samples']} frames ({result['elapsed']:.2f}s){extra} -> {result['csv']}"
                )
        except Exception as exc:
            cancelled = (self.capturing or self.recording) and self.session.cancel.is_set()
            self.pending = None
            self._pending_record = None
            self.loading = self.capturing = self.connected = False
            self._set_recording_ui(False)
            self._watch(False)
            if kind in ("read", "capture", "record"):
                self._queue("close", None, self.session.close)
            self._set_status("[!] Cancelled" if cancelled else f"[!] {kind}: {exc}", "#ff5f56")

    def _set_recording_ui(self, active: bool) -> None:
        self.recording = active
        btn = self.query_one("#btn-timed-rec", Button)
        btn.set_class(active, "running")
        btn.label = "F5:Stop" if active else "F5:Rec"
        self._refresh_top_strip()

    def action_timed_record(self) -> None:
        if self.recording or self._pending_record:
            self.action_cancel_capture()
            return
        if self.loading or self.capturing or isinstance(self.screen, (Prompt, RecordModal)):
            return
        if not self.selected or not self.fw:
            self._set_status("[!] Add variables to LIVE WATCH first")
            return
        default_csv = str(self._rec_dir / datetime.now().strftime("record_%Y%m%d_%H%M%S.csv"))
        modal = RecordModal(self.selected, self.watched, default_csv, self._rec_rate, self._rec_duration)

        def on_done(values):
            if not values:
                return
            try:
                exprs = list(values["expressions"])
                if not exprs:
                    raise ValueError("Select at least one variable")
                rate_hz = float(values["rate"])
                duration_s = float(values["duration"])
                if not math.isfinite(rate_hz) or rate_hz < 0:
                    raise ValueError("Rate Hz must be >= 0 (0 = max speed)")
                if not math.isfinite(duration_s) or duration_s < 0:
                    raise ValueError("Duration s must be >= 0 (0 = until stop)")
                raw_path = values["path"].strip().strip('"')
                if not raw_path:
                    raise ValueError("Save path is required")
                save_path = Path(raw_path)
                if save_path.exists() and save_path.is_dir():
                    save_path = save_path / datetime.now().strftime("record_%Y%m%d_%H%M%S.csv")
                elif not save_path.suffix:
                    save_path = save_path.with_suffix(".csv")
                save_path = save_path.resolve()
                self._rec_rate = rate_hz
                self._rec_duration = duration_s
                self._rec_dir = save_path.parent
                self._pending_record = {
                    "expressions": exprs,
                    "rate_hz": rate_hz,
                    "duration": duration_s,
                    "csv": str(save_path),
                }
                self.resume = self.watching
                self._watch(False)
                self._set_recording_ui(True)
                self._set_status("REC queued | Esc/F5 stop & save")
                if not self.job or self.job[0] == "close":
                    self._start_timed_record()
            except Exception as exc:
                self._set_status(f"[!] {exc}", "#ff5f56")

        self.push_screen(modal, on_done)

    def _start_timed_record(self) -> None:
        cfg, self._pending_record = self._pending_record, None
        self.session.cancel.clear()
        self._queue("record", cfg, self._run_timed_record, cfg)

    def _run_timed_record(self, cfg: dict) -> dict:
        exprs = cfg["expressions"]
        rate_hz = cfg["rate_hz"]
        duration_s = cfg["duration"]
        csv_path = Path(cfg["csv"])
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        req = replace(self.base, expressions=tuple(exprs))
        sampler = make_sampler(req, channels(req, self.fw))
        backend = self.session.backend
        period = (1.0 / rate_hz) if rate_hz > 0 else 0.0
        start_t = None
        samples = 0
        elapsed = 0.0
        early = False
        self.session.stats = {"samples": 0, "elapsed": 0.0}
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["Time (s)", *exprs])
            while True:
                if self.session.cancel.is_set():
                    early = True
                    break
                values, _ = sampler.sample(backend)
                now = time.perf_counter()
                if start_t is None:
                    start_t = now
                elapsed = now - start_t
                if duration_s > 0 and samples > 0 and elapsed > duration_s:
                    break
                writer.writerow([f"{elapsed:.6f}", *values])
                samples += 1
                if samples % 16 == 0:
                    f.flush()
                self.session.stats = {
                    "samples": samples,
                    "elapsed": elapsed,
                    "latest": dict(zip(exprs, values)),
                }
                if duration_s > 0 and elapsed >= duration_s:
                    break
                if period > 0:
                    wait_s = (start_t + samples * period) - time.perf_counter()
                    if wait_s > 0 and self.session.cancel.wait(wait_s):
                        early = True
                        break
            f.flush()
        wave_str = None
        if samples > 0:
            wave_path = csv_path.with_suffix(".html")
            try:
                render_wave(str(csv_path), str(wave_path), allow_single=True)
                wave_str = str(wave_path)
            except Exception:
                wave_str = None
        return {"samples": samples, "elapsed": elapsed, "csv": str(csv_path), "wave": wave_str, "early": early}

    def action_record_capture(self):
        if self.loading or self.capturing or self.recording:
            return
        if not self.selected:
            self._set_status("[!] Select channels first")
            return
        try:
            self.pending = self._build_request(True)
        except ValueError as exc:
            self._set_status(f"[!] {exc}", "#ff5f56")
            return
        self.resume = self.watching
        self.capturing = True
        self._watch(False)
        self._set_status("REC queued | Esc cancel")
        if not self.job or self.job[0] == "close":
            self._start_capture()

    def _start_capture(self):
        req, self.pending = self.pending, None
        self.session.cancel.clear()
        self._queue("capture", req, self.session.execute, req, self.fw)

    def action_cancel_capture(self):
        if self._pending_record:
            self._pending_record = None
            self._set_recording_ui(False)
            self._watch(self.resume)
            self._set_status("Cancelled before recording")
        elif self.recording:
            self.session.cancel.set()
            self._set_status("Stopping recording & saving CSV...")
        elif self.pending:
            self.pending = None
            self.capturing = False
            self._watch(self.resume)
            self._set_status("Cancelled before recording")
        elif self.capturing:
            self.session.cancel.set()

    def action_open_wave(self):
        if self.wave_path and self.wave_path.is_file():
            try:
                if not webbrowser.open(self.wave_path.as_uri()):
                    self._set_status("[!] Browser unavailable: " + str(self.wave_path))
            except (OSError, webbrowser.Error) as exc:
                self._set_status(f"[!] Browser: {exc}")
        else:
            self._set_status("[!] No completed HTML")

    def action_copy_cli(self):
        cmd = self.command
        if not cmd:
            self._set_status("[!] Check Count and channels")
            return
        try:
            clip = Path(os.environ.get("SystemRoot", "C:\\Windows")) / "System32" / "clip.exe"
            subprocess.run([str(clip)], input=cmd.encode("utf-16-le"), check=True, timeout=3)
            self._set_status("[+] Copied CLI to clipboard")
        except Exception as exc:
            self._set_status(f"[!] Clipboard failed: {exc}", "#ff5f56")

    def _dialog(self, title, fields, callback):
        if self.loading or self.capturing or self.recording or isinstance(self.screen, (Prompt, RecordModal, ElfPickerModal)):
            return
        def submit(values):
            if values is not None:
                try:
                    callback(values)
                except Exception as exc:
                    self._set_status(f"[!] {exc}", "#ff5f56")
        self.push_screen(Prompt(title, fields), submit)

    def action_open_elf(self, initial_path: str | None = None,
                        recent_match: tuple | None = None,
                        exit_on_cancel: bool = False):
        if self.loading or self.capturing or self.recording or isinstance(self.screen, (Prompt, RecordModal, ElfPickerModal)):
            return
        init = self.base.elf or "" if initial_path is None else initial_path

        def on_pick(path):
            if not path:
                if exit_on_cancel and self.fw is None:
                    self.exit()
                return
            channels, count = (), None
            if recent_match and recent_match[0]:
                try:
                    if Path(path).resolve() == Path(recent_match[0]).resolve():
                        channels, count = recent_match[1], recent_match[2]
                except Exception:
                    pass
            self.load_elf(path, channels, count)

        self.push_screen(ElfPickerModal(init), on_pick)

    def action_add(self):
        def add(v):
            expr = v["expression"].strip(" \t\r\n`\"'")
            if not expr:
                return
            if not self.fw:
                raise ValueError("F2 open ELF first")
            live_plan(self.fw, expr)
            if expr not in self.selected:
                self.selected.append(expr)
                self._sync_tree()
                self._refresh_watch_table()
                self._refresh_cli_preview()
                self._refresh_top_strip()
            self._update_inspector(expr)
            self._set_status("[+] " + expr)
        self._dialog("Add expression", {"expression": ""}, add)

    def _preset(self, name):
        if not name or not all(c.isalnum() or c in "-_" for c in name):
            raise ValueError("Use letters, digits, dash or underscore")
        return self.folder / "presets" / (name + ".json")

    def action_save_preset(self):
        def save(v):
            if not self.fw:
                raise ValueError("F2 open ELF first")
            req = self._build_request()
            path = self._preset(v["name"])
            presets.save(path, req.elf, self.selected, req.count)
            self._set_status("[+] Saved " + path.name)
        self._dialog("Save preset", {"name": "default"}, save)

    def action_load_preset(self):
        self._dialog("Load preset", {"name": "default"},
                     lambda v: self.load_elf(*presets.load(self._preset(v["name"]))))

    def action_configure(self):
        fields = {"backend": self.base.backend, "speed": self.base.speed,
                  "merge-gap": self.base.merge_gap, "burst": self.base.burst,
                  "consistency": self.base.consistency,
                  "sequence-address": "" if self.base.sequence_address is None else hex(self.base.sequence_address),
                  "Hz": self.rate,
                  "auto-open": int(self.auto_open)}
        def apply(v):
            req = replace(self.base, backend=v["backend"], speed=int(v["speed"]),
                          merge_gap=int(v["merge-gap"]), burst=int(v["burst"]),
                          consistency=v["consistency"],
                          sequence_address=int(v["sequence-address"], 0) if v["sequence-address"] else None)
            rate = int(v["Hz"])
            if req.backend not in ("cmsis-dap", "openocd") or req.consistency not in ("fast", "verify-pointer", "sequence"):
                raise ValueError("cmsis-dap/openocd | fast/verify-pointer/sequence")
            addr = req.sequence_address
            if (req.consistency == "sequence") != (addr is not None):
                raise ValueError("Only sequence requires sequence-address")
            if addr is not None and (req.burst != 1 or addr % 4 or not 0 <= addr <= 0xfffffffc):
                raise ValueError("Sequence requires aligned u32 address and burst 1")
            if not 1 <= rate <= 25 or v["auto-open"] not in ("0", "1"):
                raise ValueError("Hz 1..25 | auto-open 0/1")
            if req.merge_gap < 0 or not 1 <= req.speed <= 4294967 or req.burst < 1:
                raise ValueError("Invalid speed, merge-gap or burst")
            if req.backend == "openocd" and req.burst != 1:
                raise ValueError("OpenOCD requires burst 1")
            if req.backend == "cmsis-dap":
                req = replace(req, port=None)
            self.action_disconnect()
            self.rate, self.auto_open = rate, bool(int(v["auto-open"]))
            self.base = req
            self.session = Session(req, DemoBackend if self.demo else None)
            self._refresh_cli_preview()
            self._refresh_top_strip()
            self._set_status(f"Configured {rate}Hz | auto HTML {self.auto_open}")
        self._dialog("Setup", fields, apply)

    def action_pin(self):
        self.pinned = bool(self._active_expr and not self.pinned)
        expr = self._active_expr
        if not self.pinned:
            if isinstance(self.focused, SymbolTree):
                node = self.focused.cursor_node
                if node and node.data:
                    expr = node.data.path
            elif isinstance(self.focused, DataTable) and self.selected:
                expr = self.selected[self.focused.cursor_row]
        if expr:
            self._update_inspector(expr)

    def action_reset(self, all_rows):
        row = self.query_one(DataTable).cursor_row
        if all_rows:
            self.history.clear()
        elif 0 <= row < len(self.selected):
            self.history.pop(self.selected[row], None)
        self._refresh_watch_table()

    def action_bar(self):
        self.trend = not self.trend
        self._refresh_watch_table()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "btn-symbols":
            self.action_toggle_left()
        elif bid == "btn-row-watch":
            self.action_toggle_row_watch(from_button=True)
        elif bid == "btn-row-up":
            self.action_move_watch(-1, from_button=True)
        elif bid == "btn-row-down":
            self.action_move_watch(1, from_button=True)
        elif bid == "btn-row-del":
            self.action_remove_watch(from_button=True)
        elif bid == "btn-timed-rec":
            self.action_timed_record()
        elif bid == "btn-watch":
            self.action_toggle_watch()
        elif bid == "btn-record":
            self.action_record_capture()
        elif bid == "btn-copy":
            self.action_copy_cli()
        elif bid == "btn-theme":
            self.action_cycle_theme()

    def on_key(self, event) -> None:
        if event.key == "ctrl+v" and _paste_into_input(self.focused):
            event.stop()
            event.prevent_default()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if self.focused is event.data_table and 0 <= event.cursor_row < len(self.selected):
            self._update_inspector(self.selected[event.cursor_row])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="scry", description="Scry | Cortex-M workbench",
        epilog="Commands: demo, tui, inspect, read, capture, wave, probe. Try scry demo.")
    parser.add_argument("elf_pos", nargs="?", help="Optional ELF path")
    parser.add_argument("--elf")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--backend", choices=["cmsis-dap", "openocd"], default="cmsis-dap")
    parser.add_argument("--speed", type=int, default=8000)
    parser.add_argument("--merge-gap", type=int, default=16)
    parser.add_argument("--port", type=int)
    parser.add_argument("--dap-serial")
    parser.add_argument("--theme", choices=list(THEMES.keys()), default="amber")
    opts = parser.parse_args(argv)
    elf = opts.elf or opts.elf_pos or (str(DEMO_ELF) if opts.demo else None)
    base = Request(
        "read",
        elf=elf,
        backend=opts.backend,
        speed=opts.speed,
        merge_gap=opts.merge_gap,
        port=opts.port,
        dap_serial=opts.dap_serial,
    )
    folder = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "ocdcli"
    if opts.demo:
        folder = folder / "demo"
    app = OcdAsciiApp(base, folder, demo=opts.demo, theme_key=opts.theme, pick_elf=(elf is None))
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
