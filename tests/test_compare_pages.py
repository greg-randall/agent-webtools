"""Tests for compare_pages.py: real captures of small local pages, compared by the real tool.

Run from the repo root:  python3 -m pytest tests
"""
import functools
import http.server
import json
import random
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

SKILLS = Path(__file__).resolve().parent.parent / "skills"
TOOL = SKILLS / "compare-pages/scripts/compare_pages.py"
INSPECT = SKILLS / "inspect-page/scripts/inspect_page.py"
MARK = (255, 0, 200)

PAGE = """<!doctype html><html lang="en"><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>t</title><style>body{{margin:0;font:18px/1.5 sans-serif}}section{{padding:20px}}
.button{{display:inline-block;padding:12px 20px;background:#900;color:#fff}}{css}</style></head><body>
{top}<section><h1>Corner Bakery</h1><p>{intro}</p><a class="button" href="/apply">Apply</a></section>
<section class="hours"><h2>Hours</h2><p>Monday to Saturday</p><p>7am to 3pm</p></section>{extra}
<section><h2>Find us</h2><p>12 Main Street</p></section></body></html>"""


def page(css="", top="", intro="Sourdough and rye", extra=""):
    return PAGE.format(css=css, top=top, intro=intro, extra=extra)


class Result:
    def __init__(self, proc, out):
        self.code, self.stdout, self.stderr = proc.returncode, proc.stdout, proc.stderr
        self.folder = next(out.iterdir()) if out.exists() and any(out.iterdir()) else None

    def section(self, title):
        match = re.search(rf"^  {re.escape(title)}:\n((?:    .*\n)+)", self.stdout, re.MULTILINE)
        return match[1].splitlines() if match else []


def run(out, *args):
    proc = subprocess.run([sys.executable, str(TOOL), "--settle", "0.2", "--out", str(out), *map(str, args)],
                          capture_output=True, text=True, timeout=180, check=False)
    assert "Traceback" not in proc.stderr, proc.stderr
    return Result(proc, out)


@pytest.fixture
def compare(tmp_path):
    """Compare two pages given as HTML."""
    def go(a, b, *args):
        for name, text in (("a", a), ("b", b)):
            (tmp_path / name).mkdir(exist_ok=True)
            (tmp_path / name / "page.html").write_text(text, encoding="utf-8")
        return run(tmp_path / "out", tmp_path / "a/page.html", tmp_path / "b/page.html", *args)
    return go


def photo(path, quality=92, spot=False):
    """A smooth, slightly noisy picture, the kind that JPEG compression alters everywhere."""
    noise = random.Random(1)
    image = Image.new("RGB", (400, 300))
    image.putdata([(x // 2 + noise.randrange(12), y // 2 + 60 + noise.randrange(12), 120)
                   for y in range(300) for x in range(400)])
    if spot:
        ImageDraw.Draw(image).ellipse((150, 100, 230, 180), fill=(250, 240, 60))
    path.parent.mkdir(exist_ok=True)
    image.save(path, quality=quality)


def test_identical_pages(compare):
    r = compare(page(), page(), "--fail-on-changes")
    assert r.code == 0, r.stdout + r.stderr
    assert "desktop: no differences found" in r.stdout and "mobile: no differences found" in r.stdout
    assert {p.name for p in r.folder.iterdir()} == {"a", "b", "comparison.json", "desktop_side-by-side.png",
                                                    "mobile_side-by-side.png"}


def test_one_css_change_is_the_only_change_listed(compare):
    r = compare(page(), page(css=".button{border-radius:8px;padding:16px 20px}"), "--fail-on-changes")
    assert r.code == 1
    assert r.section("changed") == [
        '    - a.button "Apply": border-radius 0px → 8px; padding 12px 20px → 16px 20px; 8px taller [desktop, mobile]']
    assert r.section("moved only") == ['    - 8px down: 5 elements, first h2 "Hours" [desktop, mobile]']
    assert not r.section("looks different, cause not found")
    assert not r.section("only in A") and not r.section("only in B")


def test_added_banner_moves_the_rest_without_changing_it(compare):
    r = compare(page(), page(top='<div class="banner" style="height:57px;background:#fd0">Closed Monday</div>'))
    assert r.section("only in B") == ['    - div.banner "Closed Monday" [desktop, mobile]']
    assert r.section("moved only") == ['    - 57px down: 8 elements, first h1 "Corner Bakery" [desktop, mobile]']
    assert not r.section("changed") and not r.section("looks different, cause not found"), r.stdout


def test_removed_section_in_the_middle(compare):
    extra = "<section class=menu><h2>Menu</h2><p>Buns</p></section>"
    r = compare(page(extra=extra), page())
    assert r.section("only in A") == ['    - section.menu containing h2 "Menu" [desktop, mobile]']
    assert not r.section("changed") and not r.section("looks different, cause not found"), r.stdout
    assert " up: 2 elements" in r.section("moved only")[0]


def test_text_and_link_changes(compare):
    r = compare(page(), page(intro="Cinnamon buns").replace("/apply", "/jobs"), "--desktop")
    lines = "\n".join(r.section("changed"))
    assert 'text "Sourdough and rye" → "Cinnamon buns"' in lines
    assert re.search(r'a\.button "Apply": link \S*/apply → \S*/jobs', lines)


def test_inherited_style_is_listed_once_where_it_was_set(compare):
    r = compare(page(), page(css=".hours{color:rgb(0,0,200)}"), "--desktop")
    assert r.section("changed") == ["    - section.hours: color rgb(0, 0, 0) → rgb(0, 0, 200) [desktop]"]


def test_columns_that_move_separately(compare):
    columns = """<!doctype html><style>body{{margin:0;display:flex}}div{{width:50%}}p{{margin:0;height:90px}}</style>
        <div>{main}</div><div style="padding-top:{pad}px">{side}</div>"""
    main = "".join(f"<p>Main story paragraph {i}</p>" for i in range(9))
    side = "".join(f"<p>Sidebar item {i}</p>" for i in range(6))
    r = compare(columns.format(main=main, side=side, pad=0), columns.format(main=main, side=side, pad=37), "--desktop")
    assert r.section("changed") == ["    - div: padding 0px → 37px 0px 0px [desktop]"], r.stdout
    assert r.section("moved only") == ['    - 37px down: 6 elements, first p "Sidebar item 0" [desktop]']
    assert not r.section("looks different, cause not found"), r.stdout


def test_photo_recompressed_is_ignored_but_altered_is_found(compare, tmp_path):
    html = page(extra='<section><img src="photo.jpg" width=400 height=300></section>')
    photo(tmp_path / "a/photo.jpg", quality=92)
    photo(tmp_path / "b/photo.jpg", quality=60)
    assert "desktop: no differences found" in compare(html, html, "--desktop").stdout
    photo(tmp_path / "b/photo.jpg", quality=92, spot=True)
    r = run(tmp_path / "out2", tmp_path / "a/page.html", tmp_path / "b/page.html", "--desktop")
    assert len(r.section("looks different, cause not found")) == 1
    assert 'img "photo.jpg"' in r.section("looks different, cause not found")[0]


def test_photo_altered_and_moved_is_still_found(compare, tmp_path):
    extra = '<section><img src="photo.jpg" width=400 height=300></section>'
    photo(tmp_path / "a/photo.jpg")
    photo(tmp_path / "b/photo.jpg", spot=True)
    r = compare(page(extra=extra), page(extra=extra, top="<p>New line of text at the top</p>"), "--desktop")
    assert len(r.section("looks different, cause not found")) == 1, r.stdout
    assert 'img "photo.jpg"' in r.section("looks different, cause not found")[0]


def test_changed_pieces_are_outlined_and_unchanged_ones_not_saved(compare):
    filler = "".join(f"<p style='height:300px'>Filler {i}</p>" for i in range(20))
    r = compare(page(extra=filler), page(extra=filler).replace("12 Main Street", "40 Main Street"), "--desktop")
    pieces = sorted(r.folder.glob("desktop_change_*.png"))
    assert len(pieces) == 1
    assert MARK in {color for _, color in Image.open(pieces[0]).convert("RGB").getcolors(1 << 24)}


def test_hide(compare):
    clock = "<div class=clock>{}</div>"
    r = compare(page(top=clock.format("10:15")), page(top=clock.format("11:42")), "--hide", ".clock")
    assert "desktop: no differences found" in r.stdout and "mobile: no differences found" in r.stdout


def test_problems_that_appear_or_go_away(compare):
    r = compare(page(extra="<script>console.error('old one')</script>"),
                page(extra="<script>console.error('new one')</script>"), "--desktop")
    assert "console error: new one" in r.section("new problems in B")[0]
    assert "console error: old one" in r.section("problems only in A")[0]


def test_before_folder_against_the_page_now(tmp_path):
    file = tmp_path / "page.html"
    file.write_text(page(), encoding="utf-8")
    subprocess.run([sys.executable, str(INSPECT), str(file), "--size", "800x600", "--out", str(tmp_path / "before"),
                    "--freeze-animations"], check=True, capture_output=True)
    file.write_text(page(css="h2{color:red}"), encoding="utf-8")
    r = run(tmp_path / "out", tmp_path / "before", file)
    assert r.section("changed") == [
        '    - 2 elements, first h2 "Hours": color rgb(0, 0, 0) → rgb(255, 0, 0) [800x600]'], r.stdout
    next((tmp_path / "before").glob("*/800x600_elements.json")).unlink()
    old = run(tmp_path / "out2", tmp_path / "before", file)
    assert old.code == 2 and "capture it again" in old.stdout


def test_dev_and_live_noise_is_ignored(compare, tmp_path):
    photo(tmp_path / "a/photo.jpg")
    photo(tmp_path / "b/photo-400x300.jpg")
    html = '<section><a href="{}">Shop</a>{}</section>'
    image = '<img src="{}" width=400 height=300>'
    r = compare(page(extra=html.format("x", image.format("photo.jpg"))),
                page(extra=html.format("x", f"<picture>{image.format('photo-400x300.jpg')}</picture>")), "--desktop")
    assert "desktop: no differences found" in r.stdout, r.stdout


def test_links_to_sister_sites_match():
    sys.path.insert(0, str(TOOL.parent))
    import compare_pages
    side = compare_pages.Page.__new__(compare_pages.Page)
    side.origins, side.hosts = ["http://site.localhost:80"], ["site.localhost:80", "example.com"]
    assert side.local("http://shop.site.localhost:80/cart") == "//shop.example.com/cart"
    assert side.local("http://site.localhost:80/about") == "/about"
    assert side.local("https://www.example.com/jobs") == "//www.example.com/jobs"
    assert side.local("https://other.org/ https://notexample.com/") == "https://other.org/ https://notexample.com/"


def test_captures_from_before_sideways_scroll_listed_every_cause(tmp_path):
    file = tmp_path / "page.html"
    file.write_text(page(extra='<div id=wide style="width:3000px">x</div>'), encoding="utf-8")
    subprocess.run([sys.executable, str(INSPECT), str(file), "--desktop", "--out", str(tmp_path / "before"),
                    "--freeze-animations"], check=True, capture_output=True)
    report = next((tmp_path / "before").glob("*/report.json"))
    data = json.loads(report.read_text())
    old = {"overflow_px": data["runs"][0]["sideways_scroll"]["overflow_px"], "element": "div#wide"}
    data["runs"][0]["sideways_scroll"] = old
    data["runs"][0]["problems"]["sideways_scroll"] = [old]
    report.write_text(json.dumps(data))
    r = run(tmp_path / "out", tmp_path / "before", file)
    assert r.code == 0 and "desktop: no differences found" in r.stdout, r.stdout + r.stderr


def test_many_pages_ranked(tmp_path):
    servers = []
    for side in ("dev", "live"):
        (tmp_path / side).mkdir()
        for name in ("same", "small", "big"):
            link = '<p><a href="{}/same.html">Home</a></p>'
            css = {"small": ".button{background:#090}", "big": "body{background:#000}"}.get(name, "")
            handler = functools.partial(QuietHandler, directory=str(tmp_path / side))
            (tmp_path / side / f"{name}.html").write_text(page(css=css if side == "live" else "", extra=link))
        servers.append(http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler))
        threading.Thread(target=servers[-1].serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{servers[-1].server_port}"
        for file in (tmp_path / side).iterdir():
            file.write_text(file.read_text().replace("{}", base))
    paths = tmp_path / "paths.txt"
    paths.write_text("# pages\n/same.html\n/small.html\n/big.html\n")
    sites = [f"http://127.0.0.1:{s.server_port}" for s in servers]
    r = run(tmp_path / "out", *sites, "--paths-file", paths, "--desktop")
    for server in servers:
        server.shutdown()
    assert r.code == 0, r.stdout + r.stderr
    ranking = r.stdout.split("most changed first:")[1]
    assert ranking.index("/big.html") < ranking.index("/small.html")
    assert "1 with no differences" in ranking and "/same.html" not in ranking
    assert json.loads(next(r.folder.glob("*big*/comparison.json")).read_text())["sizes"]


@pytest.fixture
def redesign():
    """One site that shows its new design with ?new=1, except /judicial, which redirects and loses that."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path == "/judicial":
                self.send_response(302)
                self.send_header("Location", "/guide?id=7")
                self.end_headers()
                return
            new = "new=1" in query
            link = "/about?id=3&new=1#top" if new else "/about?id=3#top"
            body = page(css="h2{color:red}" if new else "", extra=f'<p><a href="{link}">About</a></p>').encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_comparing_a_page_with_itself_after_a_redirect_fails(redesign, tmp_path):
    r = run(tmp_path / "out", f"{redesign}/judicial", f"{redesign}/judicial?new=1", "--desktop")
    assert r.code == 2
    assert "both ended up at" in r.stdout and "/guide?id=7" in r.stdout
    assert "no differences found" not in r.stdout


def test_redirect_to_another_page_is_mentioned(redesign, tmp_path):
    r = run(tmp_path / "out", f"{redesign}/guide?id=7&new=1", f"{redesign}/judicial", "--desktop")
    assert r.code == 0 and "note: B ended up at" in r.stdout


def test_ignore_param_pairs_pages_and_quiets_links(redesign, tmp_path):
    for side, query in (("old", ""), ("new", "new=1")):
        urls = [f"{redesign}/{p}".rstrip("?&") for p in (f"one?{query}", f"two?id=1&{query}")]
        subprocess.run([sys.executable, str(INSPECT), *urls, "--desktop", "--out", str(tmp_path / side), "--settle",
                        "0.2", "--freeze-animations"], check=True, capture_output=True)
    r = run(tmp_path / "out", tmp_path / "old", tmp_path / "new", "--ignore-param", "new")
    assert r.code == 0 and "2 pages compared" in r.stdout, r.stdout + r.stderr
    assert "color rgb(0, 0, 0) → rgb(255, 0, 0)" in r.stdout and "link" not in r.stdout


def test_paths_file_with_a_query_on_the_site_address(redesign, tmp_path):
    (tmp_path / "paths.txt").write_text("/one\n/two?id=1\n")
    r = run(tmp_path / "out", redesign, f"{redesign}/?new=1", "--paths-file", tmp_path / "paths.txt", "--desktop",
            "--ignore-param", "new")
    assert r.code == 0, r.stdout + r.stderr
    assert f"B: {redesign}/one?new=1" in r.stdout and f"B: {redesign}/two?id=1&new=1" in r.stdout
    assert "link" not in r.stdout


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def test_page_that_cannot_be_loaded(tmp_path):
    (tmp_path / "page.html").write_text(page())
    r = run(tmp_path / "out", tmp_path / "page.html", "http://127.0.0.1:9/", "--desktop")
    assert r.code == 2 and "B could not be loaded" in r.stdout
