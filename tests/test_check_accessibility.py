"""Tests for check_accessibility.py: the real tool in a real browser, on pages served from this machine.

Run from the repo root:  python3 -m pytest tests
The WAVE test downloads the WAVE extension the first time it runs.
"""
import http.server
import io
import json
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import ClassVar

import pytest
from PIL import Image

TOOL = Path(__file__).resolve().parent.parent / "skills/check-accessibility/scripts/check_accessibility.py"
MARK = (255, 0, 200)


def photo(left, right):
    """Left half one gray, right half another."""
    image = Image.new("RGB", (800, 200), (left,) * 3)
    image.paste((right,) * 3, (400, 0, 800, 200))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def page(body, css="", title="Corner Bakery", lang="en"):
    return (f'<!doctype html><html lang="{lang}"><head><meta name="viewport" content="width=device-width,'
            f'initial-scale=1"><title>{title}</title><style>body{{margin:0;font:18px/1.5 sans-serif}}{css}</style>'
            f"</head><body>{body}</body></html>")


HEADER = '<header><a href="/about">About us</a><img src="/light.png" width=40 height=10></header>'
MENU_JS = """<script>for (const b of document.querySelectorAll('[aria-controls]')) {
  const list = document.getElementById(b.getAttribute('aria-controls'));
  const set = open => { b.setAttribute('aria-expanded', open); list.hidden = !open; };
  b.addEventListener('click', () => set(list.hidden));
  if (!b.dataset.noEscape) document.addEventListener('keydown', e => { if (e.key === 'Escape') set(false); });
}</script>"""
PAGES = {
    "/clean": page("""<a class=skip href="#main">Skip to content</a>
        <header><nav aria-label="Site"><button aria-expanded=false aria-controls=m>Menu</button>
        <ul id=m hidden><li><a href="/breads">Breads</a></li></ul></nav></header>
        <main id=main><h1>Corner Bakery</h1><p>Sourdough and rye, baked daily.</p>
        <div class=hero><p>Fresh every morning</p></div>
        <label><input type=checkbox class=custom><span class=box></span> Remember me</label>
        <form><label for=q>Search</label><input id=q><button>Search</button></form></main>""" + MENU_JS,
                   css=""".skip{position:absolute;left:-999px}.skip:focus{left:0;background:#fff}
        .hero{background:url(/dark.png);color:#fff;padding:20px}
        .custom{position:absolute;opacity:0;width:1px;height:1px}
        .box{display:inline-block;width:20px;height:20px;border:1px solid #333}
        .custom:focus+.box{outline:3px solid #00f}"""),
    "/rules": page("""<main><h1>Title</h1><img src="/light.png"><p style="color:#bbb">Pale words</p>
        <h4>Skipped ahead</h4><a href="/more">Read more</a></main>""", title="", lang=""),
    "/photo": page("""<main><h1>Photo</h1><div class=half><p id=bad>White words across the whole picture here,
        running from the dark side to the light side of it</p></div>
        <div class=dark><p id=good>White words on a dark picture</p></div>
        <div class="dark veil"><p id=veiled>White words under a dark see-through layer</p></div>
        <div class="news"><p id=passes>November 2026 Alumni Newsletter, just dark enough to pass</p></div></main>""",
                   css="""div{width:800px;height:120px;color:#fff;background-size:cover}p{margin:0}
        .veil{position:relative}.veil::after{content:"";position:absolute;inset:0;background:rgba(0,0,0,.8)}
        .news{position:relative;background:#cfced1;color:#9e1b32;font-style:italic}
        .news::after{content:"";position:absolute;inset:0;background:linear-gradient(#0000001a,#0000001a)}
        .half{background-image:url(/half.png)}.dark{background-image:url(/dark.png)}"""),
    "/focus": page("""<main><h1>Focus</h1><a href="/a">Has a ring</a> <a id=noring href="/b">Has no ring</a>
        <a id=offscreen href="/c">Nowhere</a> <div id=fake onclick="1">Fake button</div>
        <label>Name <input id=plain></label></main>""",
                   css="#noring:focus,#plain:focus{outline:none}#offscreen{position:absolute;left:-999px}"),
    "/trap": page("""<main><h1>Trap</h1><a href="/a">One</a><textarea aria-label=Code
        onkeydown="if (event.key === 'Tab') event.preventDefault()"></textarea>
        <a href="/b">Never reached</a></main>"""),
    "/dialog": page("""<main><h1>Page</h1><a href="/a">Behind</a></main><div role=dialog aria-modal=true aria-label=Hi>
        <button id=x>Yes</button><button id=y>No</button></div><script>x.focus();
        document.addEventListener('keydown', e => { if (e.key === 'Tab') { e.preventDefault();
        (document.activeElement === x ? y : x).focus(); } })</script>"""),
    "/menus": page("""<nav aria-label=Site><button id=ok aria-expanded=false aria-controls=l1>Good</button>
        <ul id=l1 hidden><li><a href="/1">One</a></li></ul>
        <button id=stuck data-no-escape=1 aria-expanded=false aria-controls=l2>No escape</button>
        <ul id=l2 hidden><li><a href="/2">Two</a></li></ul>
        <div id=mouse role=button tabindex=0 aria-expanded=false
          onclick="this.setAttribute('aria-expanded', true)">Mouse only</div></nav>
        <main><h1>Menus</h1></main>""" + MENU_JS),
    "/submenus": page("""<nav aria-label=Site><button id=outer aria-expanded=false aria-controls=l1>Menu</button>
        <ul id=l1 hidden><li aria-expanded=false><a href="/1">One</a>
        <button id=inner aria-expanded=false aria-controls=l2>More</button><ul id=l2 hidden><li>Deep</li></ul></li>
        <li><div id=deaf role=button tabindex=0 aria-expanded=false>Dead</div></li></ul></nav>
        <main><h1>Menus</h1></main>""" + MENU_JS),
    "/wide": page("""<main><h1>Wide</h1><div id=wide style="width:500px;background:#eee">Too wide</div>
        <p id=cut style="width:90px;overflow:hidden;white-space:nowrap">A long sentence that is cut off</p></main>"""),
    "/wide-bar": page("""<main><h1>Wide</h1><div id=wide style="width:500px">Too wide</div></main>
        <div id=bar style="position:fixed;left:0;bottom:0;width:700px">Cookies</div>"""),
    "/motion": page("""<main><h1>Motion</h1><div id=spin>Spinning</div><div id=still>Stops when asked</div></main>""",
                    css="""@keyframes s{to{transform:translateX(50px)}}div{width:99px}
        #spin,#still{animation:s 1s infinite}
        @media (prefers-reduced-motion:reduce){#still{animation:none}}"""),
    "/form": page("""<main><h1>Sign up</h1><form id=signup method=post action="/submitted">
        <label for=e>Email</label><input id=e name=e><button>Send</button><p id=msg></p></form></main>
        <script>signup.addEventListener('submit', ev => { if (location.hash !== '#server') { ev.preventDefault();
        fetch('/submitted', {method: 'POST', body: 'x'}).catch(() => {});
        navigator.sendBeacon('/submitted', 'x'); msg.textContent = 'Email is required'; } })</script>"""),
    "/form-good": page("""<main><h1>Sign up</h1><form id=signup method=post action="/submitted" novalidate>
        <label for=e>Email</label><input id=e name=e aria-describedby=msg required><p id=msg role=alert></p>
        <button>Send</button></form></main><script>signup.addEventListener('submit', ev => { ev.preventDefault();
        msg.textContent = 'Email is required'; e.setAttribute('aria-invalid', true); e.focus(); })</script>"""),
    "/wave": page("""<main><h1>Icons</h1><div id=chat onclick="1">Chat</div><div id=card onclick="1"><img alt=Shop
        src="/light.png"></div><button id=empty></button><img id=pic src="/light.png"><select id=pick><option>1</option>
        </select><p id=small style="font-size:8px">Tiny words that are hard to read for everyone</p></main>"""),
    "/shared1": page(HEADER + "<main><h1>One</h1><p>Fine</p></main>"),
    "/shared2": page(HEADER + '<main><h1>Two</h1><p id=pale style="color:#bbb">Pale</p></main>'),
}
IMAGES = {"/light.png": photo(250, 250), "/dark.png": photo(20, 20), "/half.png": photo(20, 250)}


class Handler(http.server.BaseHTTPRequestHandler):
    posts: ClassVar[list] = []

    def answer(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in IMAGES:
            self.answer(200, "image/png", IMAGES[self.path])
        elif self.path in PAGES:
            self.answer(200, "text/html; charset=utf-8", PAGES[self.path].encode())
        else:
            self.answer(404, "text/plain", b"missing")

    def do_POST(self):
        self.posts.append(self.path)
        self.answer(200, "text/html", b"received")

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


class Result:
    def __init__(self, proc, out):
        self.code, self.stdout, self.stderr = proc.returncode, proc.stdout, proc.stderr
        self.folders = sorted(out.iterdir()) if out.exists() else []
        self.reports = [json.loads((f / "report.json").read_text(encoding="utf-8")) for f in self.folders]

    def found(self, level, rule=None):
        """Elements listed under a rule, e.g. {"a#noring"}; or the rules found at a level."""
        findings = [f for report in self.reports for f in report["findings"] if f["level"] == level]
        if rule is None:
            return {f["rule"] for f in findings}
        return {(f["element"] or "").split(' "')[0] for f in findings if f["rule"] == rule}


@pytest.fixture
def check(site, tmp_path):
    def go(*args):
        args = [site + a if a.startswith("/") else a for a in args]
        proc = subprocess.run([sys.executable, str(TOOL), "--settle", "0.2", "--out", str(tmp_path / "out"), *args],
                              capture_output=True, text=True, timeout=180, check=False)
        assert "Traceback" not in proc.stderr, proc.stderr
        return Result(proc, tmp_path / "out")
    return go


def test_clean_page_has_nothing_to_report(check):
    r = check("/clean", "--fail-on-problems")
    assert r.code == 0, r.stdout
    assert r.reports[0]["findings"] == [], r.stdout
    assert "no problems found" in r.stdout


def test_rules(check):
    r = check("/rules", "--only", "rules", "--fail-on-problems")
    assert r.code == 1
    assert {"image-alt", "color-contrast", "document-title", "html-has-lang"} <= r.found("problem")
    assert {"heading-order", "vague-link"} <= r.found("advice")
    assert "WCAG 1.1.1" in r.stdout and "needs 4.5:1 (#bbbbbb on #ffffff)" in r.stdout
    assert "[desktop, mobile]" in r.stdout


def test_problems_are_marked_on_the_picture(check):
    r = check("/rules", "--only", "rules", "--desktop")
    marked = list(r.folders[0].glob("desktop_marked_*.png"))
    assert len(marked) == 1
    assert MARK in {color for _, color in Image.open(marked[0]).convert("RGB").getcolors(1 << 24)}


def test_text_over_photos_is_measured(check):
    r = check("/photo", "--only", "rules", "--desktop")
    assert r.found("problem", "photo-contrast") == {"p#bad", "p#veiled"}, r.stdout
    assert "color-contrast" not in r.found("look"), r.stdout


def test_keyboard_focus(check):
    r = check("/focus", "--only", "keyboard", "--desktop")
    assert r.found("problem", "focus-visible") == {"a#noring"}, r.stdout
    assert r.found("problem", "focus-offscreen") == {"a#offscreen"}
    assert r.found("problem", "not-focusable") == {"div#fake"}
    assert r.found("advice", "focus-caret-only") == {"input#plain"}
    order = (r.folders[0] / "desktop_tab-order.txt").read_text()
    assert order.index("Has a ring") < order.index("Has no ring") < order.index("input#plain")


def test_keyboard_trap(check):
    assert check("/trap", "--only", "keyboard", "--desktop").found("problem", "keyboard-trap") == {"textarea"}


def test_open_dialog_is_not_a_trap(check):
    r = check("/dialog", "--only", "keyboard", "--desktop")
    assert "keyboard-trap" not in r.found("problem")
    assert "stays inside an open dialog" in r.stdout


def test_menus(check):
    r = check("/menus", "--only", "menus", "--desktop")
    assert r.found("problem", "menu-keyboard") == {"div#mouse"}, r.stdout
    assert r.found("advice", "menu-escape") == {"button#stuck"}


def test_submenus_are_tried_too(check):
    r = check("/submenus", "--only", "menus", "--desktop")
    assert r.found("problem", "menu-keyboard") == {"div#deaf"}, r.stdout
    assert "3 menus tried" in r.stdout and not r.found("look"), r.stdout


def test_reflow(check):
    r = check("/wide", "--only", "reflow")
    assert r.found("problem", "reflow") == {"div#wide"}, r.stdout
    assert r.found("look", "text-cut-off") == {"p#cut"}


def test_reflow_does_not_blame_fixed_bars(check):
    assert check("/wide-bar", "--only", "reflow").found("problem", "reflow") == {"div#wide"}


def test_reduced_motion(check):
    assert check("/motion", "--only", "motion").found("advice", "reduced-motion") == {"div#spin"}


def test_empty_form_never_reaches_the_site(check):
    Handler.posts.clear()
    r = check("/form", "--submit-form", "#signup", "--only", "reflow", "--desktop")
    assert {"form-error-not-linked", "form-error-silent"} <= r.found("look"), r.stdout
    server = check("/form#server", "--submit-form", "#signup", "--only", "reflow", "--desktop")
    assert "form-sent-empty" in server.found("look"), server.stdout
    assert Handler.posts == []


def test_good_form(check):
    r = check("/form-good", "--submit-form", "#signup", "--only", "reflow", "--desktop")
    assert r.reports[0]["findings"] == [], r.stdout


def test_within_and_shared_problems(check):
    r = check("/shared1", "/shared2", "--only", "rules", "--desktop")
    shared, rest = r.stdout.split("On several pages")[1].split("http://", 1)
    assert "image-alt" in shared and "2 pages" in shared
    assert "image-alt" not in rest and "color-contrast" in rest
    inside = check("/shared2", "--only", "rules", "--desktop", "--within", "main")
    assert inside.reports[-1]["findings"] and {f["rule"] for f in inside.reports[-1]["findings"]} == {"color-contrast"}


def test_within_that_matches_nothing_fails(check):
    r = check("/shared1", "--only", "rules", "--within", "#nope")
    assert r.code == 2 and "nothing matches --within" in r.stdout


def test_unreachable_page(check):
    r = check("http://127.0.0.1:9/", "--desktop")
    assert r.code == 2 and "FAILED" in r.stdout


def test_hide_leaves_parts_out(check):
    r = check("/rules", "--only", "rules", "--desktop", "--hide", "img")
    assert "image-alt" not in r.found("problem")


def test_wave(check):
    r = check("/rules", "/shared2", "--only", "reflow", "--wave")
    assert r.code == 0, r.stdout + r.stderr
    assert {"alt_missing", "contrast", "title_invalid", "language_missing"} <= r.found("wave_error"), r.stdout
    assert "p#pale" in r.found("wave_error", "contrast")
    assert "heading_skipped" in r.found("wave_alert")
    assert "whole page" in r.found("wave_error", "title_invalid")
    assert re.search(r"WAVE \d+\.\d+", r.stdout)


def test_wave_results_name_the_right_element(check):
    """WAVE marks elements in three ways: an icon first inside, last inside, or just after."""
    r = check("/wave", "--only", "reflow", "--wave")
    named = {f["element"].split(' "')[0] for f in r.reports[0]["findings"] if f["level"].startswith("wave")}
    assert named == {"div#chat", "div#card", "button#empty", "img#pic", "select#pick", "p#small"}, r.stdout
