import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def save(path, elf, expressions, count):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(schema_version=1, elf=str(Path(elf).resolve()), channels=list(expressions), count=count)
    with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf8") as out:
        temp = Path(out.name)
        try:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.close()
            os.replace(temp, path)
        finally:
            out.close()
            temp.unlink(missing_ok=True)


def load(path):
    data = json.loads(path.read_text(encoding="utf8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("Unsupported preset")
    names = data.get("channels")
    count = data.get("count")
    if (not isinstance(names, list) or not all(isinstance(n, str) and n for n in names)
            or len(set(names)) != len(names) or type(count) != int or count < 1
            or not isinstance(data.get("elf"), str)):
        raise ValueError("Invalid preset")
    return str((path.parent / data["elf"]).resolve()), names, count
