import json
import sys

from cli import parse
from errors import classify
from service import record, run
from waveform import render


def main():
    stats = {}
    try:
        if sys.argv[1:2] == ["tui"] and "--json" not in sys.argv:
            from tui.app import start
            return start(sys.argv[2:])
        args = parse()
        stats.update(run(args, stats))
        stats["ok"] = True
    except (Exception, KeyboardInterrupt) as exc:
        category = classify(exc)
        stats.update(ok=False, error_type=category, error=str(exc) or type(exc).__name__)
    if stats.get("samples") and args.action == "capture" and args.wave:
        try:
            stats["wave"] = render(args.csv, args.wave, allow_single=True, overview=args.overview)
        except Exception as exc:
            stats.setdefault("error_type", "output")
            stats.update(ok=False, wave_error=str(exc))
    print(json.dumps(stats, allow_nan=False, indent=None if "--json" in sys.argv else 2))
    return int(not stats["ok"])


if __name__ == "__main__":
    sys.exit(main())



