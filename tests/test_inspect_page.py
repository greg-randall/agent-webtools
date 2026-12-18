"""Tests for inspect_page.py. They run the real tool in a real browser against pages served from this machine.

Run from the repo root:  python3 -m pytest tests
"""
import http.server
import io
import json
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from PIL import Image

TOOL = Path(__file__).resolve().parent.parent / "skills/inspect-page/scripts/inspect_page.py"
VIEWPORT = '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><title>t</title>'
TALL_PX = 20000
BAND_PX = 1000


def png(width=40, height=30):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (0, 90, 200)).save(buffer, "PNG")
    return buffer.getvalue()


def band_color(i):
    return ((i * 47 + 20) % 256, (i * 91 + 60) % 256, (i * 13 + 100) % 256)


def closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


BANDS = "".join(f'<div style="height:{BAND_PX}px;background:rgb{band_color(i)}"></div>'
                for i in range(TALL_PX // BAND_PX))
PAGES = {
    "/": VIEWPORT + "<body><h1>Clean</h1><img src=/ok.png>",
    "/broken": VIEWPORT + f"""<body><img src=/missing.png><img src=/bad-bytes.png><img src=/ok.png>
        <script>console.log('just-a-log'); console.error('my-console-error');
        fetch('http://127.0.0.1:{closed_port()}/dead').catch(() => {{}});
        setTimeout(() => {{ throw new Error('my-page-error'); }}, 0);</script>""",
    "/tall": VIEWPORT + f"<style>body{{margin:0}}</style><body>{BANDS}",
    "/device": VIEWPORT + """<body><script>console.log('DEVICE ' + JSON.stringify({width: innerWidth,
        dpr: devicePixelRatio, touch: navigator.maxTouchPoints > 0, hover: matchMedia('(hover: hover)').matches,
        mobileUA: /Mobile/.test(navigator.userAgent)}))</script>""",
    "/lazy": VIEWPORT + """<style>html{scroll-behavior:smooth}</style><body><div style="height:9000px"></div>
        <img id=a data-src=/ok.png src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7">
        <script>new IntersectionObserver((es, o) => es.forEach(e => { if (e.isIntersecting) {
        a.src = a.dataset.src; o.disconnect(); } })).observe(a)</script>""",
    "/menu": VIEWPORT + """<style>body{margin:0}a{display:block;width:200px;height:50px;background:#fff}
        a:hover{background:rgb(255,0,0)}</style><body><nav><a href=#>One</a><a href=#>Two</a></nav>""",
    "/banner": VIEWPORT + """<style>body{margin:0}#b{position:fixed;inset:0;background:rgb(255,0,0)}</style><body>
        <div id=b><button onclick="b.remove()">I understand</button></div>""",
    "/wide": VIEWPORT + '<body><div id="too-wide" style="width:3000px;height:20px">x</div>',
    "/wide-clipped": VIEWPORT + '<style>body{overflow-x:hidden}</style><body><div style="width:3000px">x</div>',
    "/never-loads": VIEWPORT + "<body><h1>Visible</h1><img src=/hang>",
}


class Handler(http.server.BaseHTTPRequestHandler):
    release = threading.Event()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/hang":
            self.release.wait(60)
            return
        if path in PAGES:
            self.reply(200, "text/html; charset=utf-8", PAGES[path].encode())
        elif path == "/ok.png":
            self.reply(200, "image/png", png())
        elif path == "/bad-bytes.png":
            self.reply(200, "image/png", b"this is not a png")
        elif path == "/favicon.ico":
            self.reply(204, "image/x-icon", b"")
        else:
            self.reply(404, "text/html", b"<h1>not here</h1>")

    def reply(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="session")
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    Handler.release.set()
    server.shutdown()


class Result:
    def __init__(self, proc, out):
        self.code, self.stdout, self.stderr = proc.returncode, proc.stdout, proc.stderr
        self.folders = sorted(p for p in out.iterdir()) if out.exists() else []
        self.reports = [json.loads((f / "report.json").read_text(encoding="utf-8")) for f in self.folders]

    def files(self):
        return {p.name for p in self.folders[0].iterdir()}

    def run(self, name):
        return next(r for r in self.reports[0]["runs"] if r["name"] == name)


def inspect(out, *args):
    proc = subprocess.run([sys.executable, str(TOOL), "--settle", "0.3", "--out", str(out), *map(str, args)],
                          capture_output=True, text=True, timeout=180, check=False)
    return Result(proc, out)


@pytest.fixture(scope="session")
def broken(site, tmp_path_factory):
    return inspect(tmp_path_factory.mktemp("broken") / "out", f"{site}/broken")


def test_default_run_is_desktop_and_mobile_screenshots_and_report(site, tmp_path):
    r = inspect(tmp_path / "out", site)
    assert r.code == 0, r.stderr
    assert r.files() == {"desktop_first-screen.png", "desktop_full.png", "mobile_first-screen.png", "mobile_full.png",
                         "report.json"}
    assert "no problems found" in r.stdout
    assert [(run["width"], run["height"]) for run in r.reports[0]["runs"]] == [(1366, 768), (390, 844)]
    assert str(r.folders[0]) in r.stdout


def test_folder_name_has_time_url_and_tag(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/device?a=1&b=2", "--tag", "before fix", "--desktop", "--only", "checks")
    port = site.rsplit(":", 1)[1]
    assert re.fullmatch(rf"\d{{8}}-\d{{6}}_before-fix_127\.0\.0\.1-{port}_device_a-1-b-2", r.folders[0].name)
    assert r.reports[0]["url"] == f"{site}/device?a=1&b=2"


def test_runs_never_overwrite_each_other(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/?a=1", f"{site}/?a=1", f"{site}/?a-1", "--desktop", "--only", "checks")
    assert len(r.folders) == 3


def test_mobile_is_an_emulated_phone(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/device", "--only", "checks")

    def device(name):
        text = next(m["text"] for m in r.run(name)["console"] if m["text"].startswith("DEVICE"))
        return json.loads(text.removeprefix("DEVICE "))
    assert device("mobile") == {"width": 390, "dpr": 2, "touch": True, "hover": False, "mobileUA": True}
    assert device("desktop") == {"width": 1366, "dpr": 1, "touch": False, "hover": True, "mobileUA": False}


def test_custom_size_replaces_the_defaults(site, tmp_path):
    r = inspect(tmp_path / "out", site, "--size", "800x600", "--only", "screenshots")
    assert r.files() == {"800x600_first-screen.png", "800x600_full.png", "report.json"}
    assert Image.open(r.folders[0] / "800x600_first-screen.png").size == (800, 600)


def test_every_kind_of_problem_is_reported(broken):
    for run in broken.reports[0]["runs"]:
        problems = run["problems"]
        assert [p["text"] for p in problems["console_errors"] if "my-console" in p["text"]] == ["my-console-error"]
        assert [p["message"] for p in problems["page_errors"]] == ["my-page-error"]
        assert [p["url"].rsplit("/", 1)[1] for p in problems["http_errors"]] == ["missing.png"]
        assert [p["url"].rsplit("/", 1)[1] for p in problems["failed_requests"]] == ["dead"]
        assert {p["src"].rsplit("/", 1)[1] for p in problems["broken_images"]} == {"missing.png", "bad-bytes.png"}


def test_summary_lists_each_problem_once_with_its_sizes(broken):
    assert broken.code == 0
    for text in ("my-console-error", "my-page-error", "/dead", "bad-bytes.png"):
        lines = [line for line in broken.stdout.splitlines() if text in line]
        assert len(lines) == 1, (text, lines)
        assert "[desktop, mobile]" in lines[0]
    assert len([line for line in broken.stdout.splitlines() if "missing.png" in line]) == 1
    assert "just-a-log" not in broken.stdout


def test_fail_on_problems_sets_exit_code(site, tmp_path):
    assert inspect(tmp_path / "a", f"{site}/broken", "--desktop", "--only", "checks", "--fail-on-problems").code == 1
    assert inspect(tmp_path / "b", site, "--desktop", "--only", "checks", "--fail-on-problems").code == 0


def test_only_checks_saves_no_images(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/broken", "--desktop", "--only", "checks")
    assert r.files() == {"report.json"}
    assert "my-console-error" in r.stdout


def test_only_screenshots_prints_a_count_not_the_list(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/broken", "--desktop", "--only", "screenshots")
    assert "desktop_full.png" in r.files()
    assert "my-console-error" not in r.stdout
    assert re.search(r"\d+ problems? found", r.stdout)


def test_full_adds_network_console_html_and_text(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/broken", "--desktop", "--full")
    assert {"desktop_network.txt", "desktop_console.txt", "desktop_page.html", "desktop_text.txt"} <= r.files()
    assert "missing.png" in (r.folders[0] / "desktop_network.txt").read_text()
    assert "just-a-log" in (r.folders[0] / "desktop_console.txt").read_text()


def test_tall_page_is_complete_and_sliced(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/tall")
    for name, scale in (("desktop", 1), ("mobile", 2)):
        full = Image.open(r.folders[0] / f"{name}_full.png").convert("RGB")
        assert full.height == TALL_PX * scale
        for i in range(TALL_PX // BAND_PX):
            assert full.getpixel((50, (i * BAND_PX + BAND_PX // 2) * scale)) == band_color(i), (name, i)
        parts = r.run(name)["screenshots"]["parts"]
        bottom = 0
        for part in parts:
            assert part["top"] <= bottom, "gap between slices"
            image = Image.open(r.folders[0] / part["file"]).convert("RGB")
            assert image.height <= 1500
            assert image.tobytes() == full.crop((0, part["top"], full.width, part["top"] + image.height)).tobytes()
            bottom = part["top"] + image.height
        assert bottom == full.height


def test_no_slices(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/tall", "--desktop", "--no-slices")
    assert r.files() == {"desktop_first-screen.png", "desktop_full.png", "report.json"}


def test_lazy_images_are_loaded_even_with_smooth_scrolling(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/lazy", "--only", "checks")
    for run in r.reports[0]["runs"]:
        assert run["media"]["images"][0]["src"].endswith("/ok.png")


def test_hover_shots(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/menu", "--hover", "nav a")
    assert {"desktop_hover_1.png", "desktop_hover_2.png"} <= r.files()
    assert "mobile_hover_1.png" not in r.files()
    red = (255, 0, 0)
    first = Image.open(r.folders[0] / "desktop_hover_1.png").convert("RGB")
    second = Image.open(r.folders[0] / "desktop_hover_2.png").convert("RGB")
    assert (first.getpixel((190, 10)) == red, first.getpixel((190, 60)) == red) == (True, False)
    assert (second.getpixel((190, 10)) == red, second.getpixel((190, 60)) == red) == (False, True)


def test_hover_with_no_match_says_so(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/menu", "--desktop", "--hover", ".nope")
    assert "nothing matches --hover" in r.stdout


def test_click_removes_a_banner_before_the_first_screenshot(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/banner", "--click", "text=I understand", "--click", "#not-there")
    for name in ("desktop", "mobile"):
        image = Image.open(r.folders[0] / f"{name}_first-screen.png").convert("RGB")
        assert image.getpixel((300, 400)) == (255, 255, 255)
    assert "nothing to click for '#not-there' [desktop, mobile]" in r.stdout
    assert "I understand" not in r.stdout


def test_sideways_scrolling_is_a_problem_unless_clipped(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/wide", "--only", "checks")
    for name in ("desktop", "mobile"):
        assert re.search(rf"scrolls sideways by \d+px; widest element: div#too-wide \[{name}\]", r.stdout)
    assert "no problems found" in inspect(tmp_path / "b", f"{site}/wide-clipped", "--only", "checks").stdout


def test_page_that_never_finishes_loading_is_still_captured(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/never-loads", "--desktop", "--timeout", "3")
    assert r.code == 0, r.stdout + r.stderr
    assert "desktop_full.png" in r.files()
    assert "did not finish loading" in r.stdout and "/hang" in r.stdout


def test_batch_file_carries_on_after_a_failure(site, tmp_path):
    urls = tmp_path / "urls.txt"
    urls.write_text(f"# comment\nhttp://127.0.0.1:{closed_port()}/\n\n{site}/\n")
    r = inspect(tmp_path / "out", "--urls-file", urls, "--desktop", "--only", "checks")
    assert r.code == 2
    assert len(r.reports) == 2
    assert "FAILED" in r.stdout and "no problems found" in r.stdout


def test_http_404_page_is_captured_and_reported(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/nope", "--desktop")
    assert r.code == 0
    assert "HTTP 404" in r.stdout and "desktop_full.png" in r.files()


def test_url_without_scheme_and_local_file(site, tmp_path):
    page = tmp_path / "page.html"
    page.write_text("<!doctype html><p>hi")
    r = inspect(tmp_path / "out", site.removeprefix("http://"), page, "--desktop", "--only", "checks")
    assert r.code == 0, r.stdout + r.stderr
    assert sorted(rep["url"] for rep in r.reports) == sorted([site, page.as_uri()])


def test_bad_arguments(tmp_path):
    assert inspect(tmp_path / "out").code == 2
    r = inspect(tmp_path / "out", "http://127.0.0.1/", "--size", "big")
    assert r.code == 2 and "1366x768" in r.stderr


def test_camoufox(site, tmp_path):
    r = inspect(tmp_path / "out", f"{site}/broken", "--browser", "camoufox")
    assert r.code == 0, r.stdout + r.stderr
    assert {"desktop_full.png", "mobile_full.png"} <= r.files()
    assert Image.open(r.folders[0] / "mobile_first-screen.png").width == 390 * 2
    for text in ("my-console-error", "my-page-error", "missing.png", "bad-bytes.png"):
        assert text in r.stdout, text
    assert "narrow window, not phone emulation" in r.stdout
