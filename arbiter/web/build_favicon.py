"""Build favicon.ico and apple-touch-icon.png from static/favicon.svg.

    .venv/Scripts/python arbiter/web/build_favicon.py

Renders the SVG in headless Edge (no Pillow needed) at 16, 32 and 48 px, packs those PNGs into
one .ico (PNG-in-ICO, read by every current browser and Windows), and renders a 180 px
apple-touch-icon on the page background (iOS fills transparency with black).
"""
import base64
import struct
from pathlib import Path

STATIC = Path(__file__).resolve().parent / "static"
ICO_SIZES = (16, 32, 48)
TOUCH_SIZE, TOUCH_BG, TOUCH_PAD = 180, "#f7f7f5", 22


def render(page, svg: str, size: int, bg: str | None = None, pad: int = 0) -> bytes:
    src = "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()
    inner = size - 2 * pad
    page.set_viewport_size({"width": size, "height": size})
    page.set_content(
        f'<html><body style="margin:0;background:{bg or "transparent"}">'
        f'<img src="{src}" width="{inner}" height="{inner}" style="display:block;margin:{pad}px"></body></html>')
    page.wait_for_function("document.images[0].complete")
    return page.screenshot(omit_background=bg is None, clip={"x": 0, "y": 0, "width": size, "height": size})


def ico(pngs: dict[int, bytes]) -> bytes:
    head = struct.pack("<HHH", 0, 1, len(pngs))
    offset = 6 + 16 * len(pngs)
    entries, data = b"", b""
    for size, png in pngs.items():
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(png), offset + len(data))
        data += png
    return head + entries + data


def main() -> None:
    from playwright.sync_api import sync_playwright
    svg = (STATIC / "favicon.svg").read_text(encoding="utf-8")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(device_scale_factor=1)
        pngs = {n: render(page, svg, n) for n in ICO_SIZES}
        touch = render(page, svg, TOUCH_SIZE, TOUCH_BG, TOUCH_PAD)
        browser.close()
    (STATIC / "favicon.ico").write_bytes(ico(pngs))
    (STATIC / "apple-touch-icon.png").write_bytes(touch)
    print("wrote favicon.ico", ICO_SIZES, "and apple-touch-icon.png", TOUCH_SIZE)


if __name__ == "__main__":
    main()
