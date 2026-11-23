"""Server-side rendering of the shared SAG portal pages (``rem_shared/static/portal/``).

Both apps serve the same request form and status page; they differ only in what they fill in:
the test-mode banner and the tile source (the VPS uses online tiles, the Pi leaves it empty so
``maplayers.js`` falls back to its caching tile proxy).
"""

from __future__ import annotations

import html
from functools import lru_cache
from pathlib import Path

PORTAL_STATIC_DIR = Path(__file__).resolve().parent / "static" / "portal"

TEST_BANNER = '<div class="pt-testmode" role="alert">TEST MODE: rate limits off</div>'


@lru_cache(maxsize=16)
def _template(name: str) -> str:
    return (PORTAL_STATIC_DIR / name).read_text(encoding="utf-8")


def render(name: str, *, test_mode: bool, tile_url: str = "", tile_attribution: str = "") -> str:
    """``request.html`` / ``status.html`` with the banner and the rem-tile-* metas filled in."""
    return (
        _template(name)
        .replace("{{TEST_BANNER}}", TEST_BANNER if test_mode else "")
        .replace("{{TILE_URL}}", html.escape(tile_url, quote=True))
        .replace("{{TILE_ATTRIBUTION}}", html.escape(tile_attribution, quote=True))
    )


def closed_page(event_name: str | None, phone: str | None) -> str:
    """The friendly 'portal not open, call us at {phone}' page (public: no radio jargon)."""
    title = html.escape(event_name or "SAG request portal")
    if phone:
        p = html.escape(phone)
        tel = html.escape("".join(c for c in phone if c.isdigit() or c == "+"), quote=True)
        call = f'call us at <a class="pt-tel" href="tel:{tel}">{p}</a>'
    else:
        call = "call the event support line"
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Portal not open</title>
  <link rel="stylesheet" href="/shared/portal/css/portal.css">
</head>
<body>
  <header class="pt-head"><h1>{title}</h1></header>
  <main class="pt-main">
    <section class="pt-card pt-closed">
      <h2>The SAG request portal is not open</h2>
      <p>To request a SAG or help, please {call}.</p>
      <p class="pt-muted">For a life-threatening emergency, call 911 first.</p>
    </section>
  </main>
</body>
</html>
"""
