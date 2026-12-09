"""Static parts of the page: three.js (r128) + OrbitControls, taken from the
3D page hklforge ships (``hklforge/view/viewer.html``, MIT, inlined there for
offline use) or, failing that, eco's own copy of the earlier page."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).parent
_MARKS = ("/* three.min.js", "/* OrbitControls.js")


def _sources():
    try:
        from hklforge.view import VIEWER_HTML

        yield Path(VIEWER_HTML)
    except Exception:
        pass
    yield HERE.parent / "utilities" / "diffractometer_3d.html"


@lru_cache(maxsize=1)
def three_js() -> str:
    """three.js and OrbitControls as one script text (no <script> tags)."""
    for src in _sources():
        try:
            text = src.read_text()
        except OSError:
            continue
        blocks = re.findall(r"<script>\s*(.*?)</script>", text, flags=re.S)
        found = [next((b for b in blocks if b.lstrip().startswith(m)), None) for m in _MARKS]
        if all(found):
            return "\n".join(found)
    raise RuntimeError("no three.js found (hklforge.view or eco/utilities/diffractometer_3d.html)")


def page_html(config: dict) -> str:
    import json

    page = (HERE / "page.html").read_text()
    geom = (HERE / "geom.js").read_text()
    return (page.replace("/*THREE_JS*/", three_js())
                .replace("/*GEOM_JS*/", geom)
                .replace("/*CONFIG*/", "window.JFVIEW = " + json.dumps(config) + ";"))
