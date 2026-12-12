"""Build the one-line javascript: URLs (*-min.js) from the readable bookmarklet sources.

    python bookmarklet/build_min.py

For each export_*_bookmarklet.js: drops whole-line // comments, joins the lines (the sources end
every statement with a semicolon) and percent-encodes the characters a bookmark URL cannot hold
as is.
"""
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCES = sorted(HERE.glob("export_*_bookmarklet.js"))
ENCODE = {"%": "%25", "'": "%27", "#": "%23", "\t": " "}


def build(source: str) -> str:
    lines = [ln.strip() for ln in source.splitlines()]
    code = " ".join(ln for ln in lines if ln and not ln.startswith("//"))
    return "javascript:" + "".join(ENCODE.get(ch, ch) for ch in code)


def min_path(src: Path) -> Path:
    return src.with_name(src.stem + "-min.js")


if __name__ == "__main__":
    for src in SOURCES:
        out = min_path(src)
        out.write_text(build(src.read_text(encoding="utf-8")) + "\n", encoding="utf-8")
        print(f"wrote {out.name}")
