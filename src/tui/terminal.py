import ctypes
import os
import sys
import unicodedata


def fit(text, width):
    result = []
    for c in text:
        if unicodedata.category(c).startswith("C"):
            c = "?"
        size = 0 if unicodedata.combining(c) else 1 + (unicodedata.east_asian_width(c) in "WF")
        if size > width:
            break
        result.append(c)
        width -= size
    return "".join(result) + " " * max(width, 0)


class Terminal:
    def __enter__(self):
        if os.name != "nt" or not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise ValueError("tui requires an interactive Windows console. Use CLI for redirected I/O.")
        import msvcrt
        self.k = ctypes.windll.kernel32
        self.handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdout.fileno()))
        self.old = ctypes.c_ulong()
        if not self.k.GetConsoleMode(self.handle, ctypes.byref(self.old)):
            raise ValueError("Console mode unavailable")
        self.full = not os.getenv("OCDCLI_BASIC") and bool(self.k.SetConsoleMode(self.handle, self.old.value | 5))
        if self.full:
            print("\033[?1049h\033[?25l", end="", flush=True)
        return self

    def __exit__(self, *exc):
        try:
            print("\033[0m\033[?25h\033[?1049l" if self.full else "", flush=True)
        finally:
            self.k.SetConsoleMode(self.handle, self.old.value)

    def draw(self, lines):
        if self.full:
            lines[0] = "\033[7m" + lines[0] + "\033[0m"
            prefix = "\033[H"
        else:
            self.k.SetConsoleCursorPosition(self.handle, 0)
            prefix = ""
        print(prefix + "\n".join(lines), end="", flush=True)

    def key(self):
        import msvcrt
        if not msvcrt.kbhit():
            return None
        key = msvcrt.getwch()
        if key in ("\0", "\xe0"):
            return {"H":"UP", "P":"DOWN", "K":"LEFT", "M":"RIGHT",
                    "<":"F2", "=":"F3", "S":"DEL"}.get(msvcrt.getwch())
        return key
