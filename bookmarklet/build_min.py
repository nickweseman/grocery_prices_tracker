"""Build export_walmart_list_bookmarklet-min.js (the one-line javascript: URL) from the readable source.

    python bookmarklet/build_min.py

Drops whole-line // comments, joins the lines (the source ends every statement with a
semicolon) and percent-encodes the characters a bookmark URL cannot hold as is.
"""
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "export_walmart_list_bookmarklet.js"
OUT = HERE / "export_walmart_list_bookmarklet-min.js"
ENCODE = {"%": "%25", "'": "%27", "#": "%23", "\t": " "}


def build(source: str) -> str:
    lines = [ln.strip() for ln in source.splitlines()]
    code = " ".join(ln for ln in lines if ln and not ln.startswith("//"))
    return "javascript:" + "".join(ENCODE.get(ch, ch) for ch in code)


if __name__ == "__main__":
    OUT.write_text(build(SRC.read_text(encoding="utf-8")) + "\n", encoding="utf-8")
    print(f"wrote {OUT.name}")
