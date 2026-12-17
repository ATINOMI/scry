from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import math
import os
import shutil
import subprocess
import sys
import time
import webbrowser

import presets
from cli import Parser
from demo import DemoBackend
from commands import export_argv, powershell
from models import Request
from service import firmware
from session import Session
from symbol_catalog import Node, children, search
from symbols import live_plan
from tui.state import State, spark
from tui.terminal import Terminal, fit


class App:
    def __init__(self, base, folder, demo=False):
        self.base, self.folder, self.demo = base, folder, demo
        self.state = State()
        self.session = Session(base, DemoBackend if demo else None)
        self.pool = ThreadPoolExecutor(1)
        self.future = self.fw = self.prompt = self.wave = None
        self.nodes, self.selected, self.history = [], [], {}
        self.cursor = self.watch_cursor = 0
        self.focus = self.resume = self.auto_open = self.queued_capture = False
        self.message = "F2 Open ELF | F3 Load preset"
        self.query = self.text = ""
        self.next_read = 0

    def close(self):
        self.session.cancel.set()
        try:
            self.pool.submit(self.session.close).result()
            if self.fw and self.state.firmware == "READY":
                presets.save(self.folder / "recent.json", self.path, self.selected, self.base.count)
        finally:
            self.pool.shutdown()

    def open(self, path, selected=(), count=1000):
        self.path = str(Path(path).resolve())
        self.state = State("INDEXING")
        self.base = replace(self.base, elf=self.path, count=count)
        self.nodes, self.history, self.selected = [], {}, list(selected)
        self.fw = None
        self.query = ""
        self.watch_cursor = 0
        self.focus = False
        self.pool.submit(self.session.close)
        self.future = self.pool.submit(firmware, self.path)
        self.message = "Reading debug information..."

    def filter(self):
        self.nodes = [Node(n) for n in search(self.names, self.query)]
        self.cursor = 0

    def request(self, capture=False):
        if not self.selected:
            raise ValueError("Select a scalar with Space")
        if self.missing:
            raise ValueError("Remove unavailable channels first")
        req = replace(self.base, expressions=tuple(self.selected), json=True)
        if not capture:
            return req
        path = Path.cwd() / datetime.now().strftime("capture_%Y%m%d_%H%M%S_%f")
        return replace(req, action="capture", csv=str(path.with_suffix(".csv")),
                       wave=str(path.with_suffix(".html")))

    def submit(self, req):
        self.session.cancel.clear()
        self.session.stats = {}
        if self.state.session != "READY":
            self.state.session = "OPENING"
        self.pending = req
        self.future = self.pool.submit(self.session.execute, req, self.fw)

    def tick(self):
        if self.future and self.future.done():
            future, self.future = self.future, None
            if self.state.firmware == "INDEXING":
                self.state.firmware = "INVALID"
                self.fw = future.result()
                self.names = sorted(self.fw.variables)
                self.filter()
                self.state.firmware = "READY"
                self.missing = set()
                for expr in self.selected:
                    try:
                        live_plan(self.fw, expr)
                    except ValueError:
                        self.missing.add(expr)
                self.message = f"{len(self.names)} symbols | {len(self.missing)} unavailable"
                presets.save(self.folder / "recent.json", self.path, self.selected, self.base.count)
                return
            try:
                result = future.result()
            except Exception:
                self.queued_capture = False
                self.state.transition("error")
                raise
            self.state.session = "READY"
            if self.pending.action == "capture":
                self.wave = Path(self.pending.wave)
                self.message = f"{result['samples']} samples | {self.pending.csv} | O HTML"
                self.state.transition("done")
                if self.resume:
                    self.state.transition("watch")
                if self.auto_open:
                    webbrowser.open(self.wave.as_uri())
            else:
                for key, v in result["values"].items():
                    self.history.setdefault(key, deque(maxlen=120)).append(v)
                self.next_read = time.monotonic() + .1
        if self.future is None and self.queued_capture:
            self.queued_capture = False
            if self.prompt == "Samples" and self.state.session == "READY":
                self.accept()
        if not self.prompt and self.future is None and self.state.activity == "WATCHING" and time.monotonic() >= self.next_read:
            self.submit(self.request())

    def ask(self, kind, text=""):
        self.prompt, self.text = kind, text

    def accept(self):
        kind, text = self.prompt, self.text
        self.prompt = None
        if kind == "Search":
            return
        if kind == "ELF":
            self.open(text.strip('"'))
        elif kind in ("Load", "Save"):
            if not text or not all(c.isalnum() or c in "_-" for c in text):
                raise ValueError("Use letters, digits, dash or underscore")
            file = self.folder / "presets" / (text + ".json")
            if kind == "Load":
                self.open(*presets.load(file))
            else:
                presets.save(file, self.path, self.selected, self.base.count)
                self.message = "Saved " + str(file)
        elif kind == "Samples":
            count = int(text)
            if count < 1:
                raise ValueError("Positive count required")
            self.base = replace(self.base, count=count)
            req = self.request(True)
            if self.future:
                self.ask("Samples", text)
                self.queued_capture = True
                return
            self.resume = self.state.activity == "WATCHING"
            self.state.transition("capture")
            self.message = req.csv
            self.submit(req)

    def key(self, k):
        if self.prompt:
            if k == "\r":
                self.accept()
            elif k == "\x1b":
                self.queued_capture = False
                self.prompt = None
            else:
                if k == "\x08":
                    self.text = self.text[:-1]
                elif len(k) == 1 and k.isprintable():
                    self.text += k
                if self.prompt == "Search":
                    self.query = self.text
                    self.filter()
            return
        if k in ("q", "Q"):
            return True
        if self.state.activity == "CAPTURING":
            if k == "\x1b":
                self.session.cancel.set()
            return
        if self.state.firmware == "INDEXING":
            return
        k = k.lower() if len(k) == 1 else k
        if k == "w" and self.state.activity == "WATCHING":
            self.state.transition("stop")
            self.message = "Paused | D releases connection"
            return
        if k == "c" and self.fw:
            self.request()
            self.ask("Samples", str(self.base.count))
            return
        if k == "o" and self.wave:
            webbrowser.open(self.wave.as_uri())
        elif k == "a":
            self.auto_open = not self.auto_open
        elif k == "\t":
            self.focus = not self.focus
        elif k in ("UP", "DOWN"):
            step = 1 if k == "DOWN" else -1
            if self.focus:
                self.watch_cursor = max(0, min(len(self.selected)-1, self.watch_cursor + step))
            else:
                self.cursor = max(0, min(len(self.nodes)-1, self.cursor + step))
        elif k in ("y", "r") and self.fw:
            req = self.request(k == "y")
            cmd = powershell([sys.executable, str(Path(sys.argv[0]).resolve()), *export_argv(req)])
            self.message = cmd
            clip = Path(os.environ["SystemRoot"]) / "System32" / "clip.exe"
            subprocess.run([str(clip)], input=cmd.encode("utf-16-le"), check=True, timeout=3)
            self.message = "Copied CLI (real backend) " + cmd
        elif self.future or self.state.activity == "WATCHING":
            self.message = "W stops watch before editing"
        elif k == "d":
            self.pool.submit(self.session.close).result()
            self.state.session = "OFFLINE"
            self.state.transition("stop")
        elif k == "F2":
            self.ask("ELF")
        elif k == "F3":
            self.ask("Load", "default")
        elif self.fw:
            if k == "/":
                self.ask("Search", self.query)
            elif k == "\x13":
                self.ask("Save", "default")
            elif k == "w":
                self.request()
                self.state.transition("watch")
                self.message = "History: last 120 readings"
            elif self.focus and self.selected and k in ("DEL", " "):
                self.missing.discard(self.selected.pop(self.watch_cursor))
                self.watch_cursor = max(0, self.watch_cursor - 1)
            elif not self.focus and self.nodes:
                self.tree_key(k)

    def tree_key(self, k):
        i = self.cursor
        node = self.nodes[i]
        end = i + 1
        while end < len(self.nodes) and self.nodes[end].depth > node.depth:
            end += 1
        if k == " ":
            if node.stop or node.disabled:
                raise ValueError("Select a scalar")
            live_plan(self.fw, node.path)
            if node.path in self.selected:
                self.selected.remove(node.path)
                self.watch_cursor = 0
            else:
                self.selected.append(node.path)
        elif k in ("RIGHT", "\r", "LEFT"):
            if end > i+1 and k != "RIGHT":
                del self.nodes[i+1:end]
            elif k == "LEFT":
                while i and self.nodes[i].depth >= node.depth and node.depth:
                    i -= 1
                self.cursor = i
            elif end == i+1:
                self.nodes[end:end] = children(self.fw, node)

    def screen(self, w, h, full):
        state = self.state
        source = "DEMO" if self.demo else self.base.backend
        header = f" Scry | {source} {state.session} | {state.activity} | {state.firmware}"
        lines = [header, f" ELF {self.base.elf or '-'} | auto HTML {self.auto_open}"]
        n = max(1, h-8)
        left = max(18, min(w//3, w-60))
        lines.append(fit(("  " if self.focus else "> ") + "Symbols /" + self.query, left)
                     + (" >" if self.focus else "  ") + "Channel          Value      Min       Max       Trend")
        for row in range(n):
            i = max(0, self.cursor-n+1) + row
            j = max(0, self.watch_cursor-n+1) + row
            label = ""
            if i < len(self.nodes):
                node = self.nodes[i]
                label = (">" if i == self.cursor else " ") + "  "*node.depth
                label += ("[x] " if node.path in self.selected else "[ ] ") + node.label
            watch = ""
            if j < len(self.selected):
                name = self.selected[j]
                values = self.history.get(name, ())
                watch = ("> " if j == self.watch_cursor else "  ") + fit(name[-15:], 16)
                valid = [v for v in values if v is not None and math.isfinite(v)]
                if valid and values[-1] is not None:
                    watch += "".join(f"{v:<10.5g}" for v in (values[-1], min(valid), max(valid)))
                    watch += spark(list(values)[-16:], full)
                else:
                    watch += "unavailable" if name in self.missing else "-"
            lines.append(fit(label, left) + "|" + watch)
        current = (self.selected[self.watch_cursor] if self.focus and self.selected else
                   self.nodes[self.cursor].path if self.nodes else "")
        lines.append(current)
        if state.activity == "CAPTURING":
            lines.append(f"Recording {self.session.stats.get('samples', 0)}/{self.base.count} | Esc cancel")
        elif self.prompt == "Samples":
            lines.append(f"Capture {len(self.selected)} channels | CSV + HTML in {Path.cwd()} | Enter start")
        else:
            lines.append(self.message)
        lines.extend([f"{self.prompt} > {self.text}_" if self.prompt else
                      "F2 ELF  F3 Load  Ctrl-S Save  / Search  Tab Focus  Space Select",
                      "W Watch  C Record  D Disconnect  A Auto  O HTML  Y Copy rec  R Copy read  Q Quit"])
        return [fit(line, w-1) for line in lines[:max(1, h-1)]]


def start(argv):
    parser = Parser(prog="scry tui")
    parser.add_argument("--elf")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--backend", choices=["cmsis-dap", "openocd"], default="openocd")
    parser.add_argument("--port", type=int)
    parser.add_argument("--dap-serial")
    opts = parser.parse_args(argv)
    demo = vars(opts).pop("demo")
    base = Request("read", **vars(opts))
    folder = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "ocdcli"
    with Terminal() as term:
        app = App(base, folder, demo)
        try:
            recent = folder / "recent.json"
            if base.elf:
                app.open(base.elf)
            elif recent.exists():
                try:
                    app.open(*presets.load(recent))
                except (ValueError, OSError) as exc:
                    app.message = str(exc)
            previous = None
            while True:
                try:
                    app.tick()
                    key = term.key()
                    if key and app.key(key):
                        return 0
                except Exception as exc:
                    app.message = str(exc)
                lines = app.screen(*shutil.get_terminal_size(), term.full)
                if lines != previous:
                    previous = lines.copy()
                    term.draw(lines)
                time.sleep(.03)
        finally:
            app.close()
