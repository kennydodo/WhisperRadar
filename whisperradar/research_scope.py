"""Which of your own channels Research is showing - decided in ONE place.

The "Research for" bar at the top of Research is the only channel picker.
Every Research tab, button and saved list asks current_id() instead of working
it out itself, so they cannot disagree.

The page address is authoritative: a `scope` value in the address or a form
wins. Without one, this browser's saved choice (a cookie), then the studio's
selected channel. 0 means "All channels".

To keep the address authoritative everywhere, carry_scope() adds the current
`scope` to every link, form and redirect that points back into Research, so
no click depends on a cookie or on whatever was picked last.
"""
from __future__ import annotations

import re

SCOPE_COOKIE = "wr_research_scope"
STUDIO_COOKIE = "wr_channel"


def _to_id(raw) -> int:
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0                      # "all" or anything else


def current_id() -> int:
    from flask import request
    for raw in (request.args.get("scope"), request.form.get("scope"),
                request.cookies.get(SCOPE_COOKIE),
                request.cookies.get(STUDIO_COOKIE)):
        if raw is not None and str(raw).strip() != "":
            return _to_id(str(raw).strip()[:12])
    return 0


_HREF = re.compile(r'href="(/research(?:\?[^"#]*)?)"')
_FORM = re.compile(r'(<form\b[^>]*\baction="(/research[^"]*)"[^>]*>)')


def _with_scope(url: str, scope: str) -> str:
    if re.search(r"[?&]scope=", url):
        return url
    return url + ("&" if "?" in url else "?") + "scope=" + scope


def carry_scope(app) -> None:
    """After every Research response: add `scope` to links, forms and
    redirects that go back into Research."""
    from flask import request

    @app.after_request
    def _carry(resp):
        if not (request.path == "/research"
                or request.path.startswith("/research/")):
            return resp
        scope = str(current_id() or "all")
        loc = resp.headers.get("Location", "")
        if loc.startswith("/research"):
            resp.headers["Location"] = _with_scope(loc, scope)
            return resp
        if (resp.mimetype != "text/html" or resp.direct_passthrough
                or request.path != "/research"):
            return resp
        html = resp.get_data(as_text=True)

        def href(m):
            return 'href="' + _with_scope(m.group(1), scope) + '"'

        def form(m):
            tag = m.group(1)
            if 'name="scope"' in m.string[m.end():m.end() + 400].split(
                    "</form>")[0]:
                return tag
            return (tag + '<input type="hidden" name="scope" value="'
                    + scope + '">')
        html = _HREF.sub(href, html)
        html = _FORM.sub(form, html)
        resp.set_data(html)
        return resp
