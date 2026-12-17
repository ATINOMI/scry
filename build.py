"""Offline, deterministic source list. Compile-check before creating zipapp."""
from pathlib import Path
from zipfile import ZipFile
import py_compile

root = Path(__file__).resolve().parent
build = root / "build"
build.mkdir(exist_ok=True)
src = root / "src"
with ZipFile(build / "scry.pyz", "w") as archive:
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src)
        py_compile.compile(str(path), str(build / "bytecode" / rel.with_suffix(".pyc")), doraise=True)
        archive.write(path, str(rel))
    archive.write(src / "pyelftools-LICENSE", "pyelftools-LICENSE")

    archive.write(src / "elftools/construct/LICENSE", "elftools/construct/LICENSE")
    for notice in ("LICENSE", "THIRD_PARTY.md"):
        archive.write(root / notice, notice)
