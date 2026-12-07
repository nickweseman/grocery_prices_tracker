"""Turn a saved product page into a small, scrubbed test fixture.

    python tests/tools/make_fixture.py SRC.html DEST.html --replace "Nick=Sam" --replace "77003=77001"

- Removes <script> blocks except JSON data (ld+json, __NEXT_DATA__, application/json),
  plus <style>, <svg>, <link>, <noscript> and comments, which the parsers never read.
- Blanks the value of hidden form inputs and anything that looks like a token.
- Applies each --replace OLD=NEW (whole word, case-sensitive) for personal details.
- Refuses to write if any OLD string is still present afterwards.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

KEEP_SCRIPT = re.compile(r"""type\s*=\s*["'](?:application/ld\+json|application/json)["']|id\s*=\s*["']__NEXT_DATA__["']""", re.I)
SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.I | re.S)
DROP_BLOCKS = [re.compile(rf"<{t}\b[^>]*>.*?</{t}\s*>", re.I | re.S) for t in ("style", "svg", "noscript", "template")]
DROP_TAGS = re.compile(r"<link\b[^>]*>", re.I)
COMMENTS = re.compile(r"<!--.*?-->", re.S)
HIDDEN_INPUT_VALUE = re.compile(r"""(<input\b[^>]*type=["']hidden["'][^>]*value=)(["'])[^"']*\2""", re.I)
_KEYS = r"(?:csrf|token|session[-_]?id|ubid|x-main|at-main|customer[-_]?id|cid)"
TOKENISH = re.compile(rf"""({_KEYS}[^"'=:&]{{0,30}}["']?\s*[:=]\s*["'])[^"']{{8,}}(["'])""", re.I)
TOKENISH_ENTITY = re.compile(rf"""({_KEYS}[^"'=:&]{{0,30}}&quot;\s*:\s*&quot;)(?:(?!&quot;).){{8,}}?(&quot;)""", re.I)


NEXT_DATA = re.compile(r'(<script\b[^>]*id="__NEXT_DATA__"[^>]*>)(.*?)(</script>)', re.S)


def prune_next_data(m: re.Match) -> str:
    """Keep only props.pageProps.initialData.data.{product, idml}: the parts the parser reads.
    Everything else (customer context, cart, account, address) is dropped."""
    try:
        data = json.loads(m.group(2))
        d = data["props"]["pageProps"]["initialData"]["data"]
        keep: dict = {"product": d.get("product"), "idml": d.get("idml")}
        sld = d.get("shoppingListDetails")
        if sld:  # list page: keep items and counts, drop owner / collaborator names
            lst = {k: v for k, v in (sld.get("list") or {}).items() if k not in ("ownerDetails",)}
            keep["shoppingListDetails"] = {"items": sld.get("items"), "pagination": sld.get("pagination"), "list": lst}
        slim = {"props": {"pageProps": {"initialData": {"data": keep}}}}
        return m.group(1) + json.dumps(slim) + m.group(3)
    except (ValueError, KeyError, TypeError):
        return ""  # unknown shape: drop it rather than risk leaking account data


def scrub(html: str, replacements: list[tuple[str, str]]) -> str:
    html = NEXT_DATA.sub(prune_next_data, html)
    html = SCRIPT.sub(lambda m: m.group(0) if KEEP_SCRIPT.search(m.group(1)) else "", html)
    for pat in DROP_BLOCKS:
        html = pat.sub("", html)
    html = DROP_TAGS.sub("", html)
    html = COMMENTS.sub("", html)
    html = HIDDEN_INPUT_VALUE.sub(r"\1\2\2", html)
    html = TOKENISH.sub(r"\1REDACTED\2", html)
    html = TOKENISH_ENTITY.sub(r"\1REDACTED\2", html)
    for old, new in replacements:
        html = re.sub(rf"(?<![A-Za-z0-9]){re.escape(old)}(?![A-Za-z0-9])", new, html)
    html = re.sub(r"\n\s*\n+", "\n", html)
    return html


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src", type=Path)
    ap.add_argument("dest", type=Path)
    ap.add_argument("--replace", action="append", default=[], help="OLD=NEW")
    a = ap.parse_args(argv)
    reps = [tuple(r.split("=", 1)) for r in a.replace]
    out = scrub(a.src.read_text(encoding="utf-8"), reps)
    left = [old for old, _ in reps if re.search(rf"(?<![A-Za-z0-9]){re.escape(old)}(?![A-Za-z0-9])", out)]
    if left:
        print(f"refusing to write {a.dest}: still contains {left}", file=sys.stderr)
        return 1
    a.dest.parent.mkdir(parents=True, exist_ok=True)
    a.dest.write_text(out, encoding="utf-8")
    print(f"{a.dest}: {a.src.stat().st_size // 1024} KB -> {len(out.encode()) // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
