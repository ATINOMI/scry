"""Dispatch the installed command and source checkout through the same entry."""
from pathlib import Path
import runpy
import sys

from . import __version__


def main():
    root = Path(__file__).resolve().parent
    if not (root / "src").is_dir():
        root = root.parent
    sys.path[:0] = [str(root / "tools"), str(root / "src")]
    args = sys.argv[1:]
    if args == ["--version"]:
        print(f"Scry {__version__}")
        return 0
    if args and args[0] in {"probe", "read", "inspect", "capture", "wave", "--json"}:
        return runpy.run_path(str(root / "src/__main__.py"))["main"]()
    from ocd_tui import main as workbench
    if args[:1] == ["demo"]:
        args = ["--demo", *args[1:]]
    elif args[:1] == ["tui"]:
        args = args[1:]
    return workbench(args)


if __name__ == "__main__":
    sys.exit(main())
