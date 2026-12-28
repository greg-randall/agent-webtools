#!/usr/bin/env python3
"""Open web pages in a real browser, take screenshots, and list what is wrong with them.

By default every page is loaded twice, as a desktop window and as an emulated phone. Each page gets its own folder,
<out>/<time>_[<tag>_]<url>/, holding for each screen size:
    <size>_first-screen.png   what is visible before scrolling
    <size>_full.png           the whole page (it is scrolled through first, so lazy-loaded images appear)
    <size>_part_<N>.png       the same image cut into readable pieces, when the page is tall
    <size>_hover_<N>.png      with --hover: the screen while each matching element is hovered
    <size>_elements.json      text, position and final styles of every visible element, for comparing captures
and always report.json, which holds everything that was found. --full adds network, console, HTML and text files.

Problems listed: page errors, console errors, HTTP errors, failed requests, broken images, videos and fonts, sideways
scrolling, and pages that never finish loading.

Examples:
    inspect_page.py http://localhost:8000/
    inspect_page.py http://localhost:8000/ --only checks
    inspect_page.py http://localhost:8000/ --mobile --tag after-fix
    inspect_page.py http://localhost:8000/ --desktop --hover "nav a"
    inspect_page.py http://localhost:8000/ --click "text=Accept cookies"
    inspect_page.py --urls-file pages.txt --out captures/before

Exit code: 0 done, 1 problems found (only with --fail-on-problems), 2 a page could not be loaded or bad arguments.
"""
import argparse
import contextlib
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

DESKTOP = {"name": "desktop", "width": 1366, "height": 768, "phone": False}
MOBILE = {"name": "mobile", "width": 390, "height": 844, "phone": True}
PHONE_SCALE = 2
PHONE_USER_AGENT_FROM = "Pixel 7"  # Playwright keeps this preset's user agent in step with its Chromium version
HOVER_PRESETS = {
    "wp-nav": "header .wp-block-navigation__container > li > a, header .wp-block-navigation__container > li > button",
}
SLICE_PX = 1500  # tall images get shrunk when an agent views them, which makes text unreadable
SLICE_OVERLAP_PX = 60  # so a line of text cut by one slice is whole in the next
MAX_PAGE_PX = 50000  # endless-scroll pages are cut off here, and the summary says so; much taller shots can fail
MAX_SCROLL_PASSES = 4  # lazy-loaders sometimes miss a single fast pass
NETWORK_IDLE_SECONDS = 5
CAUSES_SHOWN = 4  # on screen, after the widest; report.json lists everything that is too wide
ABORTED = ("net::ERR_ABORTED", "NS_BINDING_ABORTED")  # cancelled by the page itself, e.g. analytics beacons
Image.MAX_IMAGE_PIXELS = None  # these are our own screenshots, not untrusted files

SCROLL_JS = """async (maxPx) => {
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
  const go = y => window.scrollTo({top: y, left: 0, behavior: 'instant'});
  const root = document.documentElement;
  const step = Math.max(200, Math.floor(window.innerHeight * 0.8));
  for (let y = 0; y < Math.min(root.scrollHeight, maxPx); y += step) { go(y); await pause(100); }
  go(0);
}"""

WAITING_IMAGES_JS = """() => ({
  height: document.documentElement.scrollHeight,
  pending: [...document.images].filter(i => !i.complete || (i.currentSrc || i.src).startsWith('data:')).length,
})"""

# The elements that make a page scroll sideways, as [[element, pixels past the edge]], widest first.
OVERHANG_JS = """() => {
  const root = document.documentElement, style = el => getComputedStyle(el);
  const clips = el => ['hidden', 'clip'].includes(style(el).overflowX);
  if (root.scrollWidth - root.clientWidth <= 1 || clips(root) || (document.body && clips(document.body))) return [];
  // Content inside a scrolling box does not widen the page. Nor does anything fixed to the screen: on a phone it
  // stretches to fit a page that is already too wide, so it would look like the cause.
  const harmless = el => { for (let p = el; p && p !== document.body; p = p.parentElement)
    if (style(p).position === 'fixed' || (p !== el && style(p).overflowX !== 'visible')) return true; return false; };
  const edge = el => {
    let right = el.getBoundingClientRect().right;
    if (style(el).overflowX === 'visible') for (const node of el.childNodes) {  // words can stick out of their box
      if (node.nodeType !== 3 || !node.textContent.trim()) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      right = Math.max(right, range.getBoundingClientRect().right);
    }
    return Math.round(right + window.scrollX - root.clientWidth);
  };
  const found = new Map();
  for (const el of document.querySelectorAll('body *')) {
    // Only the outermost: the cells of a wide table add nothing once the table is listed.
    let parent = el.parentElement;
    while (parent && !found.has(parent)) parent = parent.parentElement;
    const past = edge(el);
    if (past > 1 && !(parent && found.get(parent) >= past) && !harmless(el)) found.set(el, past);
  }
  return [...found].sort((a, b) => b[1] - a[1]);
}"""

PAGE_JS = """async (overhang) => {
  const root = document.documentElement;
  const shown = el => el.getClientRects().length > 0;
  const name = el => el.tagName.toLowerCase() + (el.id ? '#' + el.id : '')
    + [...el.classList].map(c => '.' + c).join('');
  const broken = async i => {
    // A zero width alone is not proof: an SVG without a size is fine. decode() settles it.
    if (!(i.currentSrc || i.src) || !i.complete || i.naturalWidth) return false;
    try { await i.decode(); return false; } catch { return true; }
  };
  const images = await Promise.all([...document.images].map(async i => ({
    src: i.currentSrc || i.src, alt: i.getAttribute('alt'), natural_width: i.naturalWidth,
    natural_height: i.naturalHeight, loaded: i.complete, visible: shown(i), broken: await broken(i)})));
  const videos = [...document.querySelectorAll('video')].map(v => ({
    src: v.currentSrc || v.src, visible: shown(v), paused: v.paused, ready_state: v.readyState,
    error: v.error ? v.error.message || 'code ' + v.error.code : v.networkState === 3 ? 'no usable source' : null}));
  const fonts = [...document.fonts].map(f => ({family: f.family, weight: f.weight, style: f.style, status: f.status}));

  const overflow = root.scrollWidth - root.clientWidth;
  const hidden = el => ['hidden', 'clip'].includes(getComputedStyle(el).overflowX);
  const sideways = overflow <= 1 || hidden(root) || (document.body && hidden(document.body)) ? null
    : {overflow_px: overflow, elements: overhang.map(([el, past]) => ({element: name(el), past_edge_px: past}))};
  const nav = performance.getEntriesByType('navigation')[0];
  const paint = performance.getEntriesByName('first-contentful-paint')[0];
  return {
    title: document.title, page_width: root.scrollWidth, page_height: root.scrollHeight, sideways_scroll: sideways,
    text: document.body ? document.body.innerText : '', media: {images, videos, fonts},
    timing_ms: {first_byte: nav ? nav.responseStart : null, first_contentful_paint: paint ? paint.startTime : null,
                dom_ready: nav && nav.domContentLoadedEventEnd || null, load: nav && nav.loadEventEnd || null},
  };
}"""


HIDE_JS = """(selectors) => {
  const missing = selectors.filter(s => !document.querySelector(s));
  const all = selectors.join(', ');
  const hide = () => document.querySelectorAll(all).forEach(e => [e, ...e.querySelectorAll('*')].forEach(
    n => n.style && n.style.setProperty('visibility', 'hidden', 'important')));
  hide();
  // Countdowns and sliders replace their contents, so keep hiding what they add.
  new MutationObserver(hide).observe(document.documentElement, {childList: true, subtree: true});
  return missing;
}"""

# Stops animations where Playwright's screenshots do: finished if they end, back at the start if they loop.
FREEZE_JS = """() => document.getAnimations().forEach(a => {
  const end = a.effect ? a.effect.getComputedTiming().endTime : Infinity;
  if (end === Infinity) a.cancel(); else a.finish();
})"""

ELEMENTS_JS = """(props) => {
  const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'BR', 'WBR', 'SOURCE', 'TRACK', 'LINK', 'META']);
  const round = n => Math.round(n * 10) / 10;
  const elements = [], styles = [], styleIndex = new Map();
  const visit = (el, parent) => {
    if (skip.has(el.tagName)) return;
    const css = getComputedStyle(el);
    if (css.display === 'none') return;
    const r = el.getBoundingClientRect();
    // <picture> only chooses which image file to load, so it is passed over like an invisible wrapper.
    if (r.width > 0 && r.height > 0 && css.visibility === 'visible' && el.tagName !== 'PICTURE') {
      const style = {};
      for (const p of props) style[p] = css.getPropertyValue(p);
      for (const side of ['top', 'right', 'bottom', 'left'])  // an absent border still has a color; leave it out
        if (css.getPropertyValue(`border-${side}-width`) === '0px') style[`border-${side}`] = 'none';
      const key = JSON.stringify(style);
      if (!styleIndex.has(key)) { styleIndex.set(key, styles.length); styles.push(style); }
      const own = [...el.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ');
      elements.push({
        tag: el.tagName.toLowerCase(), id: el.id || '', classes: el.getAttribute('class') || '',
        text: (own.trim() || el.getAttribute('placeholder') || '').replace(/\\s+/g, ' ').trim(),
        src: el.currentSrc || (typeof el.src === 'string' ? el.src : '') || '',
        href: typeof el.href === 'string' ? el.href : '', alt: el.getAttribute('alt'),
        box: [round(r.left + scrollX), round(r.top + scrollY), round(r.width), round(r.height)],
        parent, style: styleIndex.get(key)});
      parent = elements.length - 1;
    }
    if (el.tagName.toLowerCase() !== 'svg') for (const child of el.children) visit(child, parent);
  };
  if (document.body) visit(document.body, null);
  return {elements, styles};
}"""
INHERITED_STYLES = [
    "color", "font-family", "font-size", "font-style", "font-weight", "letter-spacing", "line-height",
    "list-style-type", "text-align", "text-shadow", "text-transform",
]
OWN_STYLES = [
    "background-color", "background-image", "background-position", "background-size", "border-top", "border-right",
    "border-bottom", "border-left", "border-radius", "box-shadow", "display", "flex-direction", "align-items",
    "justify-content", "gap", "float", "margin", "padding", "object-fit", "opacity", "overflow", "position",
    "text-decoration-line", "transform", "z-index",
]


def parse_size(text):
    match = re.fullmatch(r"([1-9]\d*)[xX]([1-9]\d*)", text)
    if not match:
        raise argparse.ArgumentTypeError(f"size must look like 1366x768, got {text!r}")
    width, height = int(match[1]), int(match[2])
    return {"name": f"{width}x{height}", "width": width, "height": height, "phone": False}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("urls", nargs="*", metavar="URL", help="page address or local HTML file")
    parser.add_argument("--urls-file", metavar="FILE", help="read more URLs from a file, one per line (# for comments)")

    what = parser.add_argument_group("what to do")
    what.add_argument("--only", choices=["screenshots", "checks"],
                      help="screenshots: images, and just a count of problems. checks: problems, no images")
    what.add_argument("--full", action="store_true", help="also save network, console, HTML and text files")
    what.add_argument("--click", action="append", default=[], metavar="SELECTOR",
                      help="click this after loading, e.g. 'text=Accept cookies' to clear a banner; repeatable")
    what.add_argument("--hide", action="append", default=[], metavar="SELECTOR",
                      help="blank out everything matching this CSS selector, keeping its space, e.g. a countdown that "
                           "would differ in every capture; repeatable")
    what.add_argument("--hover", metavar="SELECTOR",
                      help="also screenshot each matching element while hovered (not on phones). "
                           f"Presets: {', '.join(HOVER_PRESETS)}")
    what.add_argument("--no-slices", action="store_true", help="do not cut tall screenshots into pieces")

    size = parser.add_argument_group("screen sizes (default: --desktop --mobile)")
    size.add_argument("--desktop", action="store_true", help="{width}x{height} window".format(**DESKTOP))
    size.add_argument("--mobile", action="store_true",
                      help="{width}x{height} emulated phone: touch, high density, phone user agent".format(**MOBILE))
    size.add_argument("--size", action="append", type=parse_size, default=[], metavar="WxH",
                      help="plain window of any size, repeatable")

    browser = parser.add_argument_group("browser")
    browser.add_argument("--browser", choices=["chromium", "chrome", "camoucat"], default="chromium",
                         help="chromium: Playwright's own (default). chrome: installed Google Chrome. "
                              "camoucat: Firefox-based, for sites that block the others; no phone emulation")
    browser.add_argument("--headed", action="store_true", help="show the browser window")
    browser.add_argument("--settle", type=float, default=1.0, metavar="SEC",
                         help="extra wait for late changes (default: 1)")
    browser.add_argument("--timeout", type=float, default=60.0, metavar="SEC",
                         help="longest wait for a page to load, or for one screenshot (default: 60)")
    browser.add_argument("--freeze-animations", action="store_true",
                         help="finish CSS animations before each screenshot, so repeat runs match")
    browser.add_argument("--insecure", action="store_true", help="accept invalid HTTPS certificates")

    output = parser.add_argument_group("output")
    output.add_argument("--out", default="captures", metavar="DIR", help="parent folder (default: captures)")
    output.add_argument("--tag", help="label to put in the folder name, e.g. before-fix")
    output.add_argument("--fail-on-problems", action="store_true", help="exit 1 if any problem is found")

    args = parser.parse_args()
    if args.only == "checks" and args.hover:
        parser.error("--hover takes screenshots, so it cannot be combined with --only checks")
    if args.urls_file:
        try:
            lines = Path(args.urls_file).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            parser.error(f"cannot read --urls-file: {exc}")
        args.urls += [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
    if not args.urls:
        parser.error("give at least one URL, or --urls-file")
    args.urls = [full_url(url) for url in args.urls]
    args.sizes = [s for s, wanted in ((DESKTOP, args.desktop), (MOBILE, args.mobile)) if wanted] + args.size
    args.sizes = args.sizes or [DESKTOP, MOBILE]
    return args


def full_url(text):
    """Accept addresses as people type them: localhost:8000, example.com/page, page.html."""
    if re.match(r"[a-z][a-z0-9+.-]*://|(data|about):", text, re.IGNORECASE):
        return text
    if Path(text).is_file():
        return Path(text).resolve().as_uri()
    local = re.match(r"(localhost|[\w.-]+\.localhost|127\.[\d.]+|0\.0\.0\.0|\[::1\])(?=[:/?#]|$)", text, re.IGNORECASE)
    return ("http://" if local else "https://") + text


def slug(text):
    return re.sub(r"[^A-Za-z0-9._]+", "-", text).strip("-")


def make_folder(args, url):
    parsed = urlparse(url)
    pieces = [parsed.netloc, *parsed.path.split("/"), parsed.query]
    # The folder name is only for people to recognise; report.json has the exact URL.
    name = "_".join(filter(None, map(slug, pieces)))[:120] or parsed.scheme
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    base = "_".join(filter(None, [stamp, slug(args.tag or ""), name]))
    for n in range(1, 10000):
        folder = Path(args.out) / (base if n == 1 else f"{base}_{n}")
        try:
            folder.mkdir(parents=True)
            return folder
        except FileExistsError:
            continue
    raise RuntimeError(f"too many folders named {base}")


@contextlib.contextmanager
def open_browser(args):
    """Yields (browser, options that turn a context into a phone)."""
    if args.browser == "camoucat":
        from camoucat.sync_api import Camoucat  # only needed for this option
        with Camoucat(headless=not args.headed) as browser:
            yield browser, {"device_scale_factor": PHONE_SCALE}
        return
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome" if args.browser == "chrome" else None, headless=not args.headed)
        yield browser, {"device_scale_factor": PHONE_SCALE, "is_mobile": True, "has_touch": True,
                        "user_agent": p.devices[PHONE_USER_AGENT_FROM]["user_agent"]}
        browser.close()


class Recorder:
    """Collects what the page does. Handlers only store things; nothing slow may happen inside them."""

    def __init__(self, page):
        self.start = time.time() * 1000
        self.requests, self.responses, self.finished, self.failures = [], {}, set(), {}
        self.console, self.page_errors, self.dialogs = [], [], []
        # Lambdas, because Playwright cannot attach built-in methods such as list.append.
        page.on("request", lambda r: self.requests.append(r))
        page.on("response", lambda r: self.responses.__setitem__(r.request, r))
        page.on("requestfinished", lambda r: self.finished.add(r))
        page.on("requestfailed", lambda r: self.failures.__setitem__(r, r.failure or "failed"))
        page.on("console", self.on_console)
        page.on("pageerror", lambda e: self.page_errors.append(
            {"at_ms": self.now(), "name": e.name, "message": e.message, "stack": e.stack}))
        page.on("dialog", self.on_dialog)

    def now(self):
        return round(time.time() * 1000 - self.start)

    def on_console(self, message):
        where = message.location or {}
        self.console.append({"at_ms": self.now(), "type": message.type, "text": message.text,
                             "url": where.get("url"), "line": where.get("lineNumber")})

    def on_dialog(self, dialog):
        self.dialogs.append({"at_ms": self.now(), "type": dialog.type, "message": dialog.message})
        dialog.dismiss()

    def describe_requests(self):
        rows = []
        for request in self.requests:
            response, timing = self.responses.get(request), request.timing
            began = timing["startTime"]
            row = {"url": request.url, "method": request.method, "type": request.resource_type,
                   "status": response.status if response else None, "failure": self.failures.get(request),
                   "unfinished": request not in self.finished and request not in self.failures,
                   "start_ms": round(began - self.start) if began > 0 else None,
                   "first_byte_ms": round(timing["responseStart"]) if timing["responseStart"] >= 0 else None,
                   "total_ms": round(timing["responseEnd"]) if timing["responseEnd"] >= 0 else None, "bytes": None}
            if request in self.finished:
                with contextlib.suppress(PlaywrightError):  # sizes are unavailable for some cached responses
                    row["bytes"] = request.sizes()["responseBodySize"]
            rows.append(row)
        return rows


def scroll_through(page, notes):
    """Scroll down and back until lazy-loaded images have stopped arriving. Returns True if the page is too tall to
    capture whole."""
    previous = None
    for _ in range(MAX_SCROLL_PASSES):
        page.evaluate(SCROLL_JS, MAX_PAGE_PX)
        page.wait_for_timeout(300)
        state = page.evaluate(WAITING_IMAGES_JS)
        if state["pending"] == 0 or state == previous:
            break
        previous = state
    with contextlib.suppress(PlaywrightTimeoutError):  # some pages keep a connection open for good
        page.wait_for_load_state("networkidle", timeout=NETWORK_IDLE_SECONDS * 1000)
    too_tall = page.evaluate("document.documentElement.scrollHeight") > MAX_PAGE_PX
    if too_tall:
        notes.append(f"very tall or endless page: only the first {MAX_PAGE_PX}px were scrolled and captured")
    return too_tall


def save_slices(full_path, first_screen_path, folder, name):
    with Image.open(first_screen_path) as image:
        one_screen = image.height
    with Image.open(full_path) as image:
        if image.height <= max(SLICE_PX, one_screen):
            return []
        tops = [0]
        while tops[-1] + SLICE_PX < image.height:
            tops.append(tops[-1] + SLICE_PX - SLICE_OVERLAP_PX)
        parts = []
        for n, top in enumerate(tops, 1):
            file = f"{name}_part_{n:0{len(str(len(tops)))}}.png"
            image.crop((0, top, image.width, min(top + SLICE_PX, image.height))).save(folder / file)
            parts.append({"file": file, "top": top})
        return parts


def hover_shots(page, args, size, folder, notes, shoot):
    if size["phone"]:
        notes.append("--hover skipped: phones have no hover")
        return []
    elements = page.locator(HOVER_PRESETS.get(args.hover, args.hover))
    count = elements.count()
    if not count:
        notes.append(f"nothing matches --hover {args.hover!r}")
    shots = []
    for i in range(count):
        element = elements.nth(i)
        file = f"{size['name']}_hover_{i + 1:0{len(str(count))}}.png"
        try:
            element.hover(timeout=3000)
        except PlaywrightError as exc:
            notes.append(f"could not hover match {i + 1} of {count}: {first_line(exc)}")
            continue
        page.wait_for_timeout(400)
        shoot(folder / file)
        shots.append({"file": file, "text": element.inner_text().strip()})
    return shots


def inspect(browser, phone_options, url, size, args, folder):
    """Load one page at one size. Returns everything found; a failure is recorded in "error", not raised."""
    run = {"name": size["name"], "width": size["width"], "height": size["height"], "error": None, "notes": [],
           "screenshots": {}}
    if size["phone"] and args.browser == "camoucat":
        run["notes"].append("narrow window, not phone emulation (camoucat cannot emulate phones)")
    recorder = context = None
    try:
        context = browser.new_context(viewport={"width": size["width"], "height": size["height"]},
                                      ignore_https_errors=args.insecure, **(phone_options if size["phone"] else {}))
        page = context.new_page()
        page.set_default_timeout(args.timeout * 1000)
        recorder = Recorder(page)
        capture(page, url, size, args, folder, run)
    except PlaywrightError as exc:
        run["error"] = first_line(exc)
    run["requests"] = recorder.describe_requests() if recorder else []
    for key in ("console", "page_errors", "dialogs"):
        run[key] = getattr(recorder, key) if recorder else []
    run["problems"] = find_problems(run)
    if context:
        with contextlib.suppress(PlaywrightError):  # already gone if the browser crashed
            context.close()
    return run


def load_page(page, url, args, run):
    """Open a page, wait for it to settle, and do what --click and --hide ask."""
    run["load_timeout"] = False
    response = page.goto(url, wait_until="commit")
    try:
        page.wait_for_load_state("load")
    except PlaywrightTimeoutError:
        run["load_timeout"] = True
    page.wait_for_timeout(args.settle * 1000)
    run["status"], run["final_url"] = response.status if response else None, page.url

    for selector in args.click:
        target = page.locator(selector).filter(visible=True).first
        if target.count():
            target.click(timeout=5000)
            page.wait_for_timeout(500)
        else:
            run["notes"].append(f"nothing to click for {selector!r}")

    if args.hide:
        run["notes"] += [f"nothing matches --hide {s!r}" for s in page.evaluate(HIDE_JS, args.hide)]


def capture(page, url, size, args, folder, run):
    name, shots = size["name"], run["screenshots"]

    def shoot(path, **options):
        page.screenshot(path=path, animations="disabled" if args.freeze_animations else "allow", **options)

    load_page(page, url, args, run)
    if args.only != "checks":
        shots["first_screen"] = f"{name}_first-screen.png"
        shoot(folder / shots["first_screen"])
    too_tall = scroll_through(page, run["notes"])
    page.wait_for_timeout(args.settle * 1000)
    run.update(page.evaluate(f"async () => ({PAGE_JS})(({OVERHANG_JS})())"))
    if args.freeze_animations:
        page.evaluate(FREEZE_JS)
    elements = page.evaluate(ELEMENTS_JS, INHERITED_STYLES + OWN_STYLES)
    (folder / f"{name}_elements.json").write_text(json.dumps(elements, ensure_ascii=False), encoding="utf-8")
    if args.full:
        (folder / f"{name}_page.html").write_text(page.content(), encoding="utf-8")
    if args.only != "checks":
        shots["full"] = f"{name}_full.png"
        clip = {"clip": {"x": 0, "y": 0, "width": run["page_width"], "height": MAX_PAGE_PX}} if too_tall else {}
        shoot(folder / shots["full"], full_page=True, **clip)
        shots["parts"] = []
        if not args.no_slices:
            shots["parts"] = save_slices(folder / shots["full"], folder / shots["first_screen"], folder, name)
        if args.hover:
            shots["hover"] = hover_shots(page, args, size, folder, run["notes"], shoot)


def find_problems(run):
    media = run.get("media", {"images": [], "videos": [], "fonts": []})
    requests = run["requests"]
    return {
        "load_timeout": [{"waiting_for": [r["url"] for r in requests if r["unfinished"]]}]
        if run.get("load_timeout") else [],
        "page_errors": run["page_errors"],
        "console_errors": [m for m in run["console"] if m["type"] == "error"],
        "http_errors": [r for r in requests if r["status"] and r["status"] >= 400],
        "failed_requests": [r for r in requests if r["failure"] and not r["failure"].startswith(ABORTED)],
        "broken_images": [i for i in media["images"] if i["broken"]],
        "broken_videos": [v for v in media["videos"] if v["error"]],
        "broken_fonts": [f for f in media["fonts"] if f["status"] == "error"],
        "sideways_scroll": [run["sideways_scroll"]] if run.get("sideways_scroll") else [],
    }


def first_line(error):
    return str(error).strip().splitlines()[0]


def short_url(url):
    return f"(inline data: URL, {len(url)} characters; see report.json)" if url.startswith("data:") else url


def problem_lines(run):
    """One readable line per problem. The same failure seen two ways (a 404 is also a console error and a broken
    image) is listed once here; report.json keeps every version."""
    problems = run["problems"]
    known = {r["url"] for r in problems["http_errors"] + problems["failed_requests"]}
    for p in problems["load_timeout"]:
        waiting = ", ".join(map(short_url, p["waiting_for"])) or "unknown"
        yield f"did not finish loading in time; still waiting for: {waiting}"
    for p in problems["page_errors"]:
        yield f"page error: {p['name']}: {p['message']}"
    for p in problems["console_errors"]:
        if not (p["url"] in known and p["text"].startswith("Failed to load resource")):
            place = f" ({short_url(p['url'])}:{p['line']})" if p["url"] else ""
            yield f"console error: {p['text']}{place}"
    for p in problems["http_errors"]:
        yield f"HTTP {p['status']}: {p['method']} {p['url']}"
    for p in problems["failed_requests"]:
        yield f"request failed: {p['method']} {p['url']} ({p['failure']})"
    for p in problems["broken_images"]:
        if p["src"] not in known:
            yield f"broken image: {short_url(p['src'])}"
    for p in problems["broken_videos"]:
        if p["src"] not in known:
            yield f"broken video: {short_url(p['src']) or '(no source)'} ({p['error']})"
    for p in problems["broken_fonts"]:
        yield f"font did not load: {p['family']} {p['weight']} {p['style']}"
    for p in problems["sideways_scroll"]:
        # Older captures have just one "element". They still need to work as the "before" of a comparison.
        names = [e["element"] for e in p.get("elements", [p])]
        names = list(filter(None, names)) or ["unknown"]
        rest = names[1:1 + CAUSES_SHOWN]
        more = len(names) - 1 - len(rest)
        yield (f"page scrolls sideways by {p['overflow_px']}px; widest element: {names[0]}"
               + (f"; also too wide: {', '.join(rest)}" if rest else "")
               + (f" and {more} more, see report.json" if more else ""))


def merge_by_size(runs, lines_for):
    """{line: "desktop, mobile x3"}, so a problem seen at several sizes is printed once."""
    merged = {}
    for run in runs:
        for line in lines_for(run):
            counts = merged.setdefault(line, {})
            counts[run["name"]] = counts.get(run["name"], 0) + 1
    return {line: ", ".join(size + (f" x{n}" if n > 1 else "") for size, n in counts.items())
            for line, counts in merged.items()}


def print_summary(url, runs, args, folder):
    print(f"\n{url}")
    for run in runs:
        if run["error"]:
            print(f"  {run['name']}: FAILED: {run['error']}")
            continue
        load = run["timing_ms"]["load"]
        aborted = sum(1 for r in run["requests"] if (r["failure"] or "").startswith(ABORTED))
        facts = [f"HTTP {run['status']}" if run["status"] else None, f"loaded in {load / 1000:.1f}s" if load else None,
                 f"page {run['page_width']}x{run['page_height']}", f"{len(run['requests'])} requests",
                 f"{aborted} cancelled by the page" if aborted else None]
        print(f"  {run['name']}: {', '.join(filter(None, facts))}")
        if run["final_url"].rstrip("/") != url.rstrip("/"):
            print(f"    ended up at {run['final_url']}")
        for dialog in run["dialogs"]:
            print(f"    dismissed {dialog['type']} dialog: {dialog['message']}")
    for note, sizes in merge_by_size(runs, lambda r: r["notes"]).items():
        print(f"  note: {note} [{sizes}]")

    problems = merge_by_size(runs, problem_lines)
    if problems:
        print(f"  {len(problems)} problem{'s' if len(problems) > 1 else ''} found"
              + (" (listed in report.json)" if args.only == "screenshots" else ":"))
        if args.only != "screenshots":
            for line, sizes in problems.items():
                print(f"    - {line} [{sizes}]")
    elif not any(run["error"] for run in runs):
        print("  no problems found")
    print(f"  saved in {folder}/")
    for file in sorted(p.name for p in folder.iterdir()):
        print(f"    {file}")
    return bool(problems)


def write_details(run, folder):
    """The extra text files for --full."""
    def cell(value):
        return "-" if value is None else value

    network = [f"{'start ms':>8} {'1st byte':>8} {'total ms':>8} {'bytes':>9} {'status':>6}  type        request"]
    for r in sorted(run["requests"], key=lambda r: r["start_ms"] or 0):
        status = "FAIL" if r["failure"] else "..." if r["unfinished"] else cell(r["status"])
        network.append(f"{cell(r['start_ms']):>8} {cell(r['first_byte_ms']):>8} {cell(r['total_ms']):>8} "
                       f"{cell(r['bytes']):>9} {status:>6}  {r['type']:<11} {r['method']} {r['url']}"
                       + (f"  ({r['failure']})" if r["failure"] else ""))
    console = [f"{m['at_ms']:>7}ms {m['type']}: {m['text']}" + (f"  ({m['url']}:{m['line']})" if m["url"] else "")
               for m in run["console"]]
    console += [f"{e['at_ms']:>7}ms page error: {e['stack'] or e['name'] + ': ' + e['message']}"
                for e in run["page_errors"]]
    for kind, text in (("network", "\n".join(network)), ("console", "\n".join(console)), ("text", run.get("text", ""))):
        (folder / f"{run['name']}_{kind}.txt").write_text(text + "\n", encoding="utf-8")


def main():
    args = parse_args()
    failed = problems = False
    total, done = len(args.urls) * len(args.sizes), 0
    with open_browser(args) as (browser, phone_options):
        for url in args.urls:
            folder, runs = make_folder(args, url), []
            for size in args.sizes:
                done += 1
                print(f"[{done}/{total}] {size['name']} {url}", file=sys.stderr, flush=True)
                run = inspect(browser, phone_options, url, size, args, folder)
                if args.full:
                    write_details(run, folder)
                runs.append(run)
                failed = failed or bool(run["error"])
            report = {"url": url, "tag": args.tag,
                      "captured_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                      "browser": f"{args.browser} {browser.version}",
                      "settings": {"browser": args.browser, "click": args.click, "hide": args.hide,
                                   "freeze_animations": args.freeze_animations}, "runs": runs}
            (folder / "report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
            problems = print_summary(url, runs, args, folder) or problems
            sys.stdout.flush()
    return 2 if failed else 1 if problems and args.fail_on_problems else 0


if __name__ == "__main__":
    sys.exit(main())
