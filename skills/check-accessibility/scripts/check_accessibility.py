#!/usr/bin/env python3
"""Check web pages for accessibility problems, against WCAG 2.1 levels A and AA.

Checks, each on a freshly loaded page:
    rules      axe-core's automated rules, plus the contrast of text over photos, measured from the rendered pixels
    keyboard   presses Tab through the page: visible focus, focus that gets stuck, controls Tab cannot reach
    menus      tries everything with aria-expanded using Enter, Space and Escape
    reflow     whether the page still fits 320px wide and at 200% zoom
    motion     animation that ignores the visitor's reduced-motion setting, and videos that start by themselves
    form       only with --submit-form: submits the form empty and checks its error messages. Nothing is sent
    wave       only with --wave: also runs the WAVE browser extension, downloaded the first time

Results come in three groups: problems (fail WCAG), things that need a person to look, and advice (good practice that
WCAG AA does not require). A problem found on several pages is listed once. Automated checks find only part of what
can be wrong, so "no problems found" does not mean a page is accessible.

Each page gets a folder, <out>/<time>_[<tag>_]<url>/, with report.json (everything), <size>_marked_<N>.png (the
problems, numbered as in the printed list), <size>_full.png, <size>_tab-order.txt and <size>_axe.json.

Examples:
    check_accessibility.py http://localhost:8000/
    check_accessibility.py http://localhost:8000/ --click "text=Accept cookies" --within main
    check_accessibility.py http://localhost:8000/ --only keyboard --desktop
    check_accessibility.py http://localhost:8000/signup --submit-form "#signup"
    check_accessibility.py --urls-file pages.txt --wave

Exit code: 0 done, 1 problems found (only with --fail-on-problems), 2 a page could not be checked or bad arguments.
"""
import argparse
import contextlib
import functools
import io
import json
import re
import shutil
import sys
import urllib.request
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from axe_playwright_python.base import AXE_SCRIPT
from PIL import Image, ImageChops, ImageDraw, ImageFont
from playwright.sync_api import Error as PlaywrightError

INSPECT = Path(__file__).resolve().parents[2] / "inspect-page" / "scripts" / "inspect_page.py"
if not INSPECT.is_file():
    sys.exit(f"check_accessibility.py needs the inspect-page tool next to it; not found: {INSPECT}")
sys.path.insert(0, str(INSPECT.parent))
import inspect_page

CHECKS = ["rules", "keyboard", "menus", "reflow", "motion"]
AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"]
LEVELS = {
    "problem": "problems (fail WCAG 2.1 A or AA)",
    "look": "needs a person to look",
    "wave_error": "WAVE errors",
    "wave_alert": "WAVE alerts (worth a look, not always wrong)",
    "advice": "advice (good practice, not required by AA)",
}
ELEMENTS_SHOWN = 5  # per printed line; --all prints everything, and report.json always has it
MAX_TABS = 500  # the output says so when a page has more
REFLOW = {"name": "320px wide", "width": 320, "height": 640, "phone": False}
ZOOM = {"name": "200% zoom", "width": 683, "height": 384, "phone": False}  # 1366x768 at 200%
FOCUS_MARGIN_PX = 8  # focus rings are drawn outside the element
SEEN_PIXELS = 8  # this many changed pixels count as a visible focus style
SEEN_DIFFERENCE = 24  # of 255
LETTER_PIXELS = 20  # fewer than this is too little text to measure
MARK = (255, 0, 200)
WAVE_ID = "jbbplnpkjmmeebjpijfedlgcdilocofh"  # WAVE's entry in the Chrome Web Store
WAVE_URL = ("https://clients2.google.com/service/update2/crx?response=redirect&acceptformat=crx3"
            "&prodversion={version}&x=id%3D{id}%26uc")
WAVE_FOLDER = Path.home() / ".cache" / "agent-webtools" / "wave"
WAVE_TERMS = "https://wave.webaim.org/terms"

# Helpers the other snippets use: __a11y.describe(element) and so on.
HELPERS_JS = """(within) => {
  const style = document.createElement('style');
  style.textContent = 'html { scroll-behavior: auto !important; }';
  document.head.append(style);
  const text = el => (el.innerText || el.value || el.getAttribute('aria-label') || el.alt || '')
    .toString().replace(/\\s+/g, ' ').trim();
  const visible = el => { const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1 && el.checkVisibility({visibilityProperty: true, opacityProperty: true}); };
  const name = el => el.tagName.toLowerCase()
    + (el.id ? '#' + el.id : el.classList.length ? '.' + el.classList[0] : '');
  const describe = el => {
    const r = el.getBoundingClientRect(), words = text(el);
    const copy = el.cloneNode(false);
    return {element: name(el) + (words ? ' "' + (words.length > 60 ? words.slice(0, 60) + '…' : words) + '"' : ''),
            html: copy.outerHTML, box: [r.left + scrollX, r.top + scrollY, r.width, r.height]};
  };
  window.__a11y = {text, visible, name, describe, inside: el => !within || !!el.closest(within)};
  return !within || !!document.querySelector(within);
}"""

AXE_JS = """async ([within, tags]) => {
  const r = await axe.run(within ? {include: [[within]]} : document,
    {runOnly: {type: 'tag', values: tags}, resultTypes: ['violations', 'incomplete']});
  // Targets inside iframes or shadow roots have several parts; those elements cannot be looked up from here.
  const place = n => { const el = n.target.length === 1 && typeof n.target[0] === 'string'
    ? document.querySelector(n.target[0]) : null;
    return el ? __a11y.describe(el) : {element: n.target.flat().join(' > '), html: n.html, box: null}; };
  for (const kind of ['violations', 'incomplete']) for (const rule of r[kind]) for (const n of rule.nodes)
    n.place = place(n);
  return {version: r.testEngine.version, violations: r.violations, incomplete: r.incomplete};
}"""

WORDING_JS = """() => {
  const vague =
    /^(click here|here|read more|learn more|more|more info|this|this page|link|details|continue)[ .…»>→]*$/i;
  const out = [];
  for (const a of document.querySelectorAll('a[href]')) {
    const name = a.getAttribute('aria-label') || __a11y.text(a);
    if (!a.hasAttribute('aria-labelledby') && vague.test(name) && __a11y.visible(a) && __a11y.inside(a))
      out.push({rule: 'vague-link', ...__a11y.describe(a), detail: 'goes to ' + a.getAttribute('href')});
  }
  for (const i of document.images) {
    const alt = (i.getAttribute('alt') || '').trim();
    if (/^(\\S+\\.(jpe?g|png|gif|webp|svg|avif)|image|photo|picture|img)$/i.test(alt) && __a11y.visible(i)
        && __a11y.inside(i)) out.push({rule: 'poor-alt', ...__a11y.describe(i), detail: 'alt text is "' + alt + '"'});
  }
  return out;
}"""
HEADINGS_JS = """() => [...document.querySelectorAll('h1,h2,h3,h4,h5,h6')].filter(__a11y.visible)
  .map(h => ({level: +h.tagName[1], text: __a11y.text(h)}))"""

# Where an element's own words are on screen, and how they are drawn.
LETTERS_JS = """(selector) => {
  const el = document.querySelector(selector);
  el.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
  const css = getComputedStyle(el), canvas = document.createElement('canvas').getContext('2d');
  canvas.fillStyle = css.webkitTextFillColor;
  canvas.fillRect(0, 0, 1, 1);
  const rgba = [...canvas.getImageData(0, 0, 1, 1).data];
  let left = innerWidth, top = innerHeight, right = 0, bottom = 0, cut = false;
  for (const node of el.childNodes) {
    if (node.nodeType !== 3 || !node.textContent.trim()) continue;
    const range = document.createRange();
    range.selectNodeContents(node);
    for (const r of range.getClientRects()) {
      left = Math.min(left, r.left); top = Math.min(top, r.top);
      right = Math.max(right, r.right); bottom = Math.max(bottom, r.bottom);
    }
  }
  cut = left < 0 || top < 0 || right > innerWidth || bottom > innerHeight;
  left = Math.max(0, left); top = Math.max(0, top);
  right = Math.min(innerWidth, right); bottom = Math.min(innerHeight, bottom);
  const size = parseFloat(css.fontSize), bold = parseInt(css.fontWeight) >= 700;
  return {color: rgba.slice(0, 3), alpha: rgba[3] / 255, cut, needs: size >= 24 || (bold && size >= 18.66) ? 3 : 4.5,
          clip: right - left >= 1 && bottom - top >= 1
            ? {x: left, y: top, width: right - left, height: bottom - top} : null};
}"""
PAINT_JS = """([selector, color]) => {
  const el = document.querySelector(selector);
  if (color === null) { el.setAttribute('style', el.dataset.a11yStyle); delete el.dataset.a11yStyle; return; }
  if (el.dataset.a11yStyle === undefined) el.dataset.a11yStyle = el.getAttribute('style') || '';
  el.style.setProperty('-webkit-text-fill-color', color, 'important');
  el.style.setProperty('text-decoration-color', 'transparent', 'important');
}"""

FOCUSED_JS = """(margin) => {
  let el = document.activeElement;
  while (el && el.shadowRoot && el.shadowRoot.activeElement) el = el.shadowRoot.activeElement;
  if (!el || el === document.body || el === document.documentElement) return null;
  const seen = window.__a11y.seen ||= [];
  let index = seen.indexOf(el);
  const first = index < 0;
  if (first) index = seen.push(el) - 1;
  // A styled checkbox is often an invisible input with a label drawn to look like one.
  const shown = [el, ...(el.labels || [])].filter(__a11y.visible).map(e => e.getBoundingClientRect())
    .filter(r => r.right > 0 && r.bottom > 0 && r.left < innerWidth && r.top < innerHeight);
  const left = Math.max(0, Math.min(...shown.map(r => r.left)) - margin);
  const top = Math.max(0, Math.min(...shown.map(r => r.top)) - margin);
  const right = Math.min(innerWidth, Math.max(...shown.map(r => r.right)) + margin);
  const bottom = Math.min(innerHeight, Math.max(...shown.map(r => r.bottom)) + margin);
  let covered = null;
  if (shown.length) {
    const r = shown[0];
    const top = document.elementFromPoint((Math.max(0, r.left) + Math.min(innerWidth, r.right)) / 2,
                                          (Math.max(0, r.top) + Math.min(innerHeight, r.bottom)) / 2);
    if (top && !el.contains(top) && !top.contains(el) && !top.shadowRoot
        && ![...(el.labels || [])].some(l => l.contains(top))) covered = __a11y.name(top);
  }
  return {index, first, ...__a11y.describe(el), inside: __a11y.inside(el), covered, frame: el.tagName === 'IFRAME',
          dialog: !!el.closest('dialog, [role=dialog], [role=alertdialog]'),
          typing: el.matches('textarea, [contenteditable], input:not([type=checkbox], [type=radio], [type=button], '
            + '[type=submit], [type=reset], [type=image], [type=file], [type=range], [type=color])'),
          clip: shown.length ? {x: left, y: top, width: right - left, height: bottom - top} : null};
}"""
BLUR_JS = "(i) => __a11y.seen[i].blur()"
REFOCUS_JS = "(i) => __a11y.seen[i].focus({preventScroll: true})"

UNREACHABLE_JS = """() => {
  const focusable = 'a[href], button, input, select, textarea, summary, iframe, [tabindex], [contenteditable]';
  return [...document.querySelectorAll('[onclick], [role=button], [role=link], [role=checkbox], [role=switch]')]
    .filter(el => !el.matches('body, form, label, ' + focusable) && !el.querySelector(focusable)
      && !(el.parentElement && el.parentElement.closest(focusable)) && el.getAttribute('aria-disabled') !== 'true'
      && __a11y.visible(el) && __a11y.inside(el)).map(__a11y.describe);
}"""

TOGGLES_JS = """() => {
  const all = [...document.querySelectorAll('[aria-expanded]')].filter(__a11y.inside);
  const boxes = all.filter(el => el.matches('input, select, textarea, [role=combobox]'));
  const known = window.__a11y.toggles ||= [];
  const wrapper = el => el.tabIndex < 0 && el.querySelector('button, [aria-expanded][tabindex="0"], a[aria-expanded]');
  const rest = all.filter(el => !boxes.includes(el) && !wrapper(el) && !known.includes(el));
  const added = rest.filter(__a11y.visible), start = known.length;
  known.push(...added);
  return {hidden: rest.length - added.length, comboboxes: boxes.length, toggles: added.map((el, i) => ({
    index: start + i, ...__a11y.describe(el), link: el.matches('a[href]:not([href^="#"], [href^="javascript:"])'),
    popup: el.hasAttribute('aria-haspopup') || !!el.closest('nav, header, [role=navigation]')}))};
}"""
TOGGLE_FOCUS_JS = """(i) => { const el = __a11y.toggles[i]; el.focus(); return document.activeElement === el; }"""
TOGGLE_STATE_JS = """(i) => {
  const el = __a11y.toggles[i];
  const target = (el.getAttribute('aria-controls') || '').split(/\\s+/).map(id => document.getElementById(id))
    .find(Boolean);
  return {open: el.getAttribute('aria-expanded') === 'true' && __a11y.visible(el),
          content: target ? __a11y.visible(target) : null};
}"""

FIT_JS = """() => {
  const root = document.documentElement, clips = el => ['hidden', 'clip'].includes(getComputedStyle(el).overflowX);
  const all = [...document.querySelectorAll('body *')].filter(__a11y.visible);
  const overflow = clips(root) || clips(document.body) ? 0 : root.scrollWidth - root.clientWidth;
  const contained = el => { for (let p = el.parentElement; p && p !== document.body; p = p.parentElement)
    if (getComputedStyle(p).overflowX !== 'visible') return true; return false; };
  let widest = null, edge = root.clientWidth + 1;
  if (overflow > 1) for (const el of all) {
    const right = el.getBoundingClientRect().right + scrollX;
    if (right > edge && !contained(el)) { widest = el; edge = right; }
  }
  const cut = all.filter(el => clips(el) && el.scrollWidth > el.clientWidth + 1 && __a11y.inside(el)
    && [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()));
  return {overflow, widest: widest && __a11y.inside(widest) ? __a11y.describe(widest) : null,
          outside: !!widest && !__a11y.inside(widest), cut: cut.map(__a11y.describe)};
}"""

MOTION_JS = """() => ({
  animations: [...new Set(document.getAnimations().filter(a => a.playState === 'running' && a.effect && a.effect.target
    && a.effect.getComputedTiming().endTime > 5000).map(a => a.effect.target))]
    .filter(el => __a11y.visible(el) && __a11y.inside(el)).map(__a11y.describe),
  videos: [...document.querySelectorAll('video')].filter(v => !v.paused && !v.controls && (v.loop || v.duration > 5)
    && __a11y.visible(v) && __a11y.inside(v)).map(__a11y.describe)})"""

FORM_JS = """(selector) => {
  const start = document.querySelector(selector);
  if (!start) return null;
  const form = start.closest('form') || start.querySelector('form') || start;
  const lines = [...form.querySelectorAll('*')].filter(el => __a11y.visible(el)
    && [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()));
  const old = window.__a11y.formLines;
  window.__a11y.formLines = new Map(lines.map(el => [el, el.innerText.trim()]));
  const fields = [...form.querySelectorAll('input, select, textarea')]
    .filter(f => f.type !== 'hidden' && f.type !== 'submit' && f.type !== 'button');
  const linked = new Set(fields.flatMap(f => ((f.getAttribute('aria-describedby') || '') + ' '
    + (f.getAttribute('aria-errormessage') || '')).split(/\\s+/)).filter(Boolean));
  const active = document.activeElement;
  const added = old ? lines.filter(el => old.get(el) !== el.innerText.trim() && !el.matches('button')) : [];
  return {
    ...__a11y.describe(form), fields: fields.map(f => ({...__a11y.describe(f), name: f.name, required: f.required
      || f.getAttribute('aria-required') === 'true', marked_invalid: f.getAttribute('aria-invalid') === 'true'})),
    browser_checks: !form.noValidate && form.checkValidity ? !fields.every(f => f.validity.valid) : false,
    messages: added.map(el => ({...__a11y.describe(el), text: el.innerText.trim(),
      linked: !!el.closest('label') || [...linked].some(id => { const t = document.getElementById(id);
        return t && (t.contains(el) || el.contains(t)); }),
      announced: !!el.closest('[role=alert], [role=status], [aria-live=polite], [aria-live=assertive]')})),
    focus_moved: !!active && (active.matches('[aria-invalid=true]') || added.some(el => active.contains(el)
      && active !== document.body)),
  };
}"""
SUBMIT_JS = """(selector) => {
  const start = document.querySelector(selector), form = start.closest('form') || start.querySelector('form') || start;
  const button = form.querySelector('button:not([type=button], [type=reset]), input[type=submit], input[type=image]')
    || form.querySelector('input[type=button], button');
  if (button) button.click(); else form.requestSubmit();
}"""

WAVE_START_JS = """async () => {
  const tab = (await chrome.tabs.query({})).find(t => /^(https?|file):/.test(t.url || ''));
  await serviceworker.func.runWave(tab.id, tab.url);
}"""
# WAVE puts its icon right after images, form fields, buttons and empty labels. For everything else it goes inside,
# first or last. So an icon that follows some other element, or text, belongs to the element around it.
WAVE_ELEMENTS_JS = """() => [...document.querySelectorAll('img.wave5icon')].map(icon => {
  const label = icon.alt.replace(/^[^:]*: /, '');
  let before = icon.previousSibling;
  while (before && before.nodeType === 1 && before.matches('.wave5icon, .wave5text')) before = before.previousSibling;
  const follows = before && before.nodeType === 1 && (before.matches('img, input, select, textarea, button, iframe, '
      + 'video, audio, object, embed, canvas, svg, [role=button]')
      || before.matches('label') && !before.innerText.trim())
    && (label !== 'Device dependent event handler' || [...before.attributes].some(a => a.name.startsWith('on')));
  const el = follows ? before : icon.parentElement;
  const whole = !el || el.id === 'wave5topbar';
  return {label, whole, inside: whole || __a11y.inside(el),
          ...(whole ? {element: 'whole page', html: null} : __a11y.describe(el)), box: null};
})"""


# ---------------------------------------------------------------- setting up

def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("urls", nargs="*", metavar="URL", help="page address or local HTML file")
    parser.add_argument("--urls-file", metavar="FILE", help="read more URLs from a file, one per line (# for comments)")

    what = parser.add_argument_group("what to check")
    what.add_argument("--only", action="append", choices=CHECKS, help="run just this check; repeatable")
    what.add_argument("--within", metavar="SELECTOR",
                      help="report only on this part of the page, e.g. main to leave out the header and footer")
    what.add_argument("--submit-form", metavar="SELECTOR",
                      help="also submit this form empty and check its error messages. The browser is cut off from the "
                           "network first, so nothing reaches the site")
    what.add_argument("--wave", action="store_true",
                      help=f"also run the WAVE extension (downloaded on first use; terms: {WAVE_TERMS})")
    what.add_argument("--click", action="append", default=[], metavar="SELECTOR",
                      help="click this after loading, e.g. 'text=Accept cookies' to clear a banner; repeatable")
    what.add_argument("--hide", action="append", default=[], metavar="SELECTOR", help="leave this out; repeatable")

    size = parser.add_argument_group("screen sizes for rules, keyboard and menus (default: --desktop --mobile)")
    size.add_argument("--desktop", action="store_true")
    size.add_argument("--mobile", action="store_true", help="emulated phone")
    size.add_argument("--size", action="append", type=inspect_page.parse_size, default=[], metavar="WxH")

    browser = parser.add_argument_group("browser")
    browser.add_argument("--browser", choices=["chromium", "chrome"], default="chromium")
    browser.add_argument("--headed", action="store_true", help="show the browser window")
    browser.add_argument("--settle", type=float, default=1.0, metavar="SEC", help="extra wait for late changes")
    browser.add_argument("--timeout", type=float, default=60.0, metavar="SEC", help="longest wait for a page to load")
    browser.add_argument("--insecure", action="store_true", help="accept invalid HTTPS certificates")

    output = parser.add_argument_group("output")
    output.add_argument("--all", action="store_true", help=f"print every element, not the first {ELEMENTS_SHOWN}")
    output.add_argument("--out", default="captures", metavar="DIR", help="parent folder (default: captures)")
    output.add_argument("--tag", help="label to put in the folder name")
    output.add_argument("--fail-on-problems", action="store_true", help="exit 1 if any problem or WAVE error is found")

    args = parser.parse_args()
    if args.urls_file:
        try:
            lines = Path(args.urls_file).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            parser.error(f"cannot read --urls-file: {exc}")
        args.urls += [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
    if not args.urls:
        parser.error("give at least one URL, or --urls-file")
    args.urls = list(dict.fromkeys(inspect_page.full_url(url) for url in args.urls))
    args.only = args.only or CHECKS
    args.sizes = [s for s, wanted in ((inspect_page.DESKTOP, args.desktop), (inspect_page.MOBILE, args.mobile))
                  if wanted] + args.size
    args.sizes = args.sizes or [inspect_page.DESKTOP, inspect_page.MOBILE]
    return args


class CheckError(Exception):
    """A page that cannot be checked as asked."""


class PageCheck:
    """One page: loads it as often as needed and collects findings."""

    def __init__(self, browser, phone_options, url, args, folder):
        self.browser, self.phone_options = browser, phone_options
        self.url, self.args, self.folder = url, args, folder
        self.findings, self.notes, self.shots, self.facts, self.error = [], [], {}, {}, None

    def note(self, text):
        if text not in self.notes:
            self.notes.append(text)

    def add(self, level, rule, message, size, place=None, *, wcag="", detail=""):
        place = place or {"element": None, "html": None, "box": None}
        self.findings.append({"level": level, "rule": rule, "message": message, "wcag": wcag, "size": size["name"],
                              "element": place["element"], "detail": detail, "html": place["html"],
                              "box": place["box"]})

    @contextlib.contextmanager
    def load(self, size, *, freeze=True, context=None, **options):
        """A freshly loaded and scrolled page."""
        own = context is None
        if own:
            context = self.browser.new_context(
                viewport={"width": size["width"], "height": size["height"]}, ignore_https_errors=self.args.insecure,
                **(self.phone_options if size["phone"] else {}), **options)
        page = context.new_page()
        try:
            page.set_default_timeout(self.args.timeout * 1000)
            page.on("dialog", lambda d: d.dismiss())
            run = {"notes": []}
            inspect_page.load_page(page, self.url, self.args, run)
            if run["status"] and run["status"] >= 400:
                run["notes"].append(f"the page answered HTTP {run['status']}")
            if run["load_timeout"]:
                run["notes"].append("the page did not finish loading in time")
            too_tall = inspect_page.scroll_through(page, run["notes"])
            page.wait_for_timeout(self.args.settle * 1000)
            if freeze:
                page.evaluate(inspect_page.FREEZE_JS)
            for text in run["notes"]:
                self.note(text)
            if not page.evaluate(HELPERS_JS, self.args.within):
                raise CheckError(f"nothing matches --within {self.args.within!r}")
            if freeze and own and size["name"] not in self.shots:
                self.shots[size["name"]] = self.shoot(page, size, too_tall)
            yield page
        finally:
            with contextlib.suppress(PlaywrightError):
                context.close() if own else page.close()

    def shoot(self, page, size, too_tall):
        file = f"{inspect_page.slug(size['name'])}_full.png"
        clip = {"clip": {"x": 0, "y": 0, "width": size["width"], "height": inspect_page.MAX_PAGE_PX}} \
            if too_tall else {}
        page.screenshot(path=self.folder / file, full_page=True, animations="disabled", **clip)
        return {"file": file, "scale": page.evaluate("devicePixelRatio")}

    # ------------------------------------------------------------ rules

    def check_rules(self, size):
        with self.load(size) as page:
            for frame in page.frames:
                with contextlib.suppress(PlaywrightError):  # frames come and go; axe reports any it cannot test
                    frame.evaluate(AXE_SCRIPT)
            result = page.evaluate(AXE_JS, [self.args.within, AXE_TAGS])
            (self.folder / f"{size['name']}_axe.json").write_text(json.dumps(result, indent=1, ensure_ascii=False),
                                                                  encoding="utf-8")
            self.facts["axe"] = result["version"]
            for kind in ("violations", "incomplete"):
                for rule in result[kind]:
                    self.add_axe_rule(page, size, rule, certain=kind == "violations")
            wording = {"vague-link": "Link text does not say where the link goes",
                       "poor-alt": "Alt text does not describe the image"}
            for place in page.evaluate(WORDING_JS):
                self.add("advice", place["rule"], wording[place["rule"]], size, place, detail=place["detail"])
            self.facts["headings"] = page.evaluate(HEADINGS_JS)

    def add_axe_rule(self, page, size, rule, *, certain):
        criteria = (re.fullmatch(r"wcag(\d)(\d)(\d+)", tag) for tag in rule["tags"])
        wcag = ", ".join(".".join(m.groups()) for m in criteria if m)
        level = ("problem" if wcag else "advice") if certain else "look"
        for node in rule["nodes"]:
            detail = ""
            if rule["id"] == "color-contrast":
                data = next((c["data"] for c in node["any"] if c["data"]), {})
                if certain:
                    detail = (f"{data.get('contrastRatio')}:1, needs {data.get('expectedContrastRatio')} "
                              f"({data.get('fgColor')} on {data.get('bgColor')})")
                elif node["place"]["box"]:
                    measured = measure_contrast(page, node["target"][0])
                    if measured:
                        if measured["ratio"] < measured["needs"]:
                            self.add("problem", "photo-contrast", "Text is hard to read against what is behind it",
                                     size, node["place"], wcag="1.4.3", detail=describe_contrast(measured))
                        continue
                    detail = "contrast could not be measured"
            self.add(level, rule["id"], rule["help"], size, node["place"], wcag=wcag, detail=detail)

    # ------------------------------------------------------------ keyboard

    def check_keyboard(self, size):
        with self.load(size) as page:
            for place in page.evaluate(UNREACHABLE_JS):
                self.add("problem", "not-focusable", "Can be clicked, but not reached with the keyboard", size, place,
                         wcag="2.1.1")
            stops = self.press_tab_through(page, size)
        self.facts.setdefault("tab_stops", {})[size["name"]] = len(stops)
        lines = [f"{n}. {s['element']}  at {s['box'][0]:.0f},{s['box'][1]:.0f}" for n, s in enumerate(stops, 1)]
        (self.folder / f"{size['name']}_tab-order.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def press_tab_through(self, page, size):
        stops, previous = [], None
        for _ in range(MAX_TABS):
            page.keyboard.press("Tab")
            stop = page.evaluate(FOCUSED_JS, FOCUS_MARGIN_PX)
            if stop is None:
                if stops or previous == "none":
                    return stops
                previous = "none"
                continue
            if not stop["first"]:
                if stop["frame"] and stop["index"] == previous:
                    continue  # still moving through the controls inside an iframe
                if stop["index"] == 0 and len(stops) > 1 and not stop["dialog"]:
                    return stops
                if stop["dialog"]:
                    self.note("keyboard focus stays inside an open dialog, so the rest of the page was not checked; "
                              "close it with --click to check the page")
                else:
                    self.add("problem", "keyboard-trap", "Keyboard focus gets stuck here", size, stop, wcag="2.1.2")
                return stops
            stops.append(stop)
            previous = stop["index"]
            if stop["inside"]:
                self.check_focus_style(page, size, stop)
        self.note(f"stopped after {MAX_TABS} presses of Tab; the rest of the page was not checked by keyboard")
        return stops

    def check_focus_style(self, page, size, stop):
        if stop["frame"]:
            return
        if not stop["clip"]:
            self.add("problem", "focus-offscreen", "Keyboard focus goes to something that cannot be seen", size, stop,
                     wcag="2.4.7")
            return
        focused = take(page, stop["clip"])
        page.evaluate(BLUR_JS, stop["index"])
        plain = take(page, stop["clip"])
        page.evaluate(REFOCUS_JS, stop["index"])
        if count_over(ImageChops.difference(focused, plain), SEEN_DIFFERENCE) >= SEEN_PIXELS:
            return
        if stop["covered"]:
            self.add("problem", "focus-covered", "Keyboard focus is hidden behind something", size, stop, wcag="2.4.7",
                     detail=f"covered by {stop['covered']}")
        elif stop["typing"]:
            self.add("advice", "focus-caret-only", "Only the blinking cursor shows that this field has focus", size,
                     stop)
        else:
            self.add("problem", "focus-visible", "Nothing shows that this has keyboard focus", size, stop, wcag="2.4.7")

    # ------------------------------------------------------------ menus

    def check_menus(self, size):
        with self.load(size) as page:
            found = page.evaluate(TOGGLES_JS)
            if found["comboboxes"]:
                self.note(f"{found['comboboxes']} fields with a pop-up list were not tried ({size['name']})")
            # Links would leave the page. An empty answer makes the browser stay where it is.
            page.route("**/*", lambda route: route.fulfill(status=204) if route.request.is_navigation_request()
                       else route.continue_())
            tried, left = len(found["toggles"]), found["hidden"]
            for toggle in found["toggles"]:
                try:
                    self.try_toggle(page, size, toggle)
                    if not left:
                        continue
                    # Submenus: whatever can be seen only while this one is open.
                    open_toggle(page, toggle["index"])
                    inner = page.evaluate(TOGGLES_JS)
                    tried, left = tried + len(inner["toggles"]), inner["hidden"]
                    for submenu in inner["toggles"]:
                        open_toggle(page, toggle["index"])
                        self.try_toggle(page, size, submenu, parent=toggle["index"])
                    close_toggle(page, toggle["index"])
                except PlaywrightError as exc:
                    self.note(f"could not finish trying {toggle['element']} ({size['name']}): "
                              f"{inspect_page.first_line(exc)}")
            self.facts.setdefault("menus", {})[size["name"]] = tried
            if left:
                self.note(f"menus that stayed hidden and were not tried: {left} ({size['name']})")

    def try_toggle(self, page, size, toggle, parent=None):
        i = toggle["index"]
        if not page.evaluate(TOGGLE_FOCUS_JS, i):
            self.add("look", "menu-focus", "Says it opens and closes, but cannot take keyboard focus", size, toggle,
                     wcag="2.1.1", detail="check that a button inside or beside it does the same job")
            return
        works, escape_tried = {}, False
        for key in ("Enter", "Space"):
            if parent is not None:
                open_toggle(page, parent)  # Escape may have closed it
            page.evaluate(TOGGLE_FOCUS_JS, i)
            before = page.evaluate(TOGGLE_STATE_JS, i)
            page.keyboard.press(key)
            after = wait_for_change(page, i, before)
            works[key] = after["open"] != before["open"]
            if not works[key]:
                continue
            if after["open"] and after["content"] is False:
                self.add("look", "menu-content", "Says it is open, but what it controls is not visible", size, toggle,
                         wcag="4.1.2")
            if after["open"] and not escape_tried:
                escape_tried = True
                page.keyboard.press("Escape")
                if not wait_for_change(page, i, after)["open"]:
                    continue
                if toggle["popup"]:
                    self.add("advice", "menu-escape", "Escape does not close it", size, toggle)
            page.evaluate(TOGGLE_FOCUS_JS, i)
            page.keyboard.press(key)  # put it back
            wait_for_change(page, i, after)
        if not any(works.values()):
            if toggle["link"]:
                self.add("look", "menu-link", "Link with a menu that Enter and Space do not open", size, toggle,
                         wcag="2.1.1", detail="check that the menu can be opened some other way by keyboard")
            else:
                self.add("problem", "menu-keyboard", "Does not open or close with Enter or Space", size, toggle,
                         wcag="2.1.1")
        elif not all(works.values()) and not toggle["link"]:
            failed = next(key for key, ok in works.items() if not ok)
            self.add("look", "menu-one-key", "Works with only one of Enter and Space; buttons answer to both", size,
                     toggle, detail=f"{failed} does nothing")

    # ------------------------------------------------------------ reflow, motion, form

    def check_reflow(self):
        for size in (REFLOW, ZOOM):
            with self.load(size) as page:
                fit = page.evaluate(FIT_JS)
            if fit["overflow"] > 1 and not fit["outside"]:
                detail = f"page is {fit['overflow']}px too wide"
                if size is REFLOW:
                    self.add("problem", "reflow", "Page scrolls sideways on a 320px wide screen", size, fit["widest"],
                             wcag="1.4.10", detail=detail)
                else:
                    self.add("look", "zoom", "Page scrolls sideways at 200% zoom", size, fit["widest"], detail=detail)
            for place in fit["cut"]:
                self.add("look", "text-cut-off", "Text is cut off", size, place, wcag="1.4.4, 1.4.10")

    def check_motion(self):
        size = self.args.sizes[0]
        with self.load(size, freeze=False, reduced_motion="reduce") as page:
            moving = page.evaluate(MOTION_JS)
        for place in moving["animations"]:
            self.add("advice", "reduced-motion", "Keeps moving for visitors who asked for reduced motion", size, place)
        for place in moving["videos"]:
            self.add("look", "autoplay", "Video starts by itself; check that it can be paused", size, place,
                     wcag="2.2.2")

    def check_form(self):
        size, selector = self.args.sizes[0], self.args.submit_form
        with self.load(size, service_workers="block") as page:
            before = page.evaluate(FORM_JS, selector)
            if before is None:
                raise CheckError(f"nothing matches --submit-form {selector!r}")
            attempts = []

            def block(route):
                attempts.append(f"{route.request.method} {route.request.url}")
                if route.request.is_navigation_request():
                    route.fulfill(status=204)  # stay on the page
                else:
                    route.abort()
            page.route("**/*", block)
            page.context.set_offline(True)  # and for anything that does not go through route, such as web sockets
            page.evaluate(SUBMIT_JS, selector)
            page.wait_for_timeout(1500)
            after = page.evaluate(FORM_JS, selector)
            page.screenshot(path=self.folder / "form_after-empty-submit.png", animations="disabled")
        self.facts["form"] = {"after_submit": after, "blocked_requests": attempts}
        if attempts:
            self.note(f"submitting the form tried to send {len(attempts)} requests; all were blocked")
        if before["browser_checks"]:
            self.note("the browser itself reports the empty fields of this form, so there were no messages to check")
            return
        if not after["messages"]:
            detail = "the form was sent; its checks may happen on the server, which this test does not reach" \
                if attempts else "nothing happened that this test can see"
            self.add("look", "form-sent-empty", "Submitting the empty form showed no error message", size, before,
                     wcag="3.3.1", detail=detail)
            return
        for message in after["messages"]:
            if not message["linked"]:
                self.add("look", "form-error-not-linked", "Error message is not linked to its field with "
                         "aria-describedby", size, message, wcag="1.3.1, 3.3.1")
        if not after["focus_moved"] and not any(m["announced"] for m in after["messages"]):
            self.add("look", "form-error-silent", "Errors appear without being announced to screen readers", size,
                     after["messages"][0], wcag="4.1.3", detail="no live region, and focus does not move to the error")

    # ------------------------------------------------------------ WAVE

    def check_wave(self, wave):
        size = inspect_page.DESKTOP
        with self.load(size, context=wave["context"]) as page:
            page.evaluate("document.addEventListener('waveResults', e => { window.__waveResults = e.detail.data; })")
            wave["worker"].evaluate(WAVE_START_JS)
            page.wait_for_function("window.__waveResults")
            results = page.evaluate("window.__waveResults")
            places = page.evaluate(WAVE_ELEMENTS_JS)
        if not results.get("success"):
            raise CheckError("WAVE did not finish; its answer is in wave.json")
        (self.folder / "wave.json").write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
        self.facts["wave"] = {"version": wave["version"], **results["statistics"]}
        by_label = defaultdict(list)
        for place in places:
            by_label[place["label"]].append(place)
        for category, level in (("error", "wave_error"), ("contrast", "wave_error"), ("alert", "wave_alert")):
            for rule, item in results["categories"][category]["items"].items():
                placed = by_label[item["description"]]
                for place in placed:
                    if place["inside"] and not (place["whole"] and self.args.within):
                        self.add(level, rule, item["description"], size, place)
                if len(placed) < item["count"]:
                    self.add(level, rule, item["description"], size,
                             detail=f"{item['count'] - len(placed)} that WAVE counted without showing where")

    # ------------------------------------------------------------ all of them

    def run(self, wave):
        steps = [(f"{name} {size['name']}", functools.partial(getattr(self, f"check_{name}"), size))
                 for size in self.args.sizes for name in ("rules", "keyboard", "menus") if name in self.args.only]
        steps += [(name, getattr(self, f"check_{name}")) for name in ("reflow", "motion") if name in self.args.only]
        if self.args.submit_form:
            steps.append(("form", self.check_form))
        if self.args.wave:
            steps.append(("wave", lambda: self.check_wave(wave)))
        for name, step in steps:
            print(f"    {name}", file=sys.stderr, flush=True)
            try:
                step()
            except (PlaywrightError, CheckError) as exc:
                self.error = f"{name}: {inspect_page.first_line(exc)}"
                return


# ---------------------------------------------------------------- measuring pixels

def take(page, clip):
    return Image.open(io.BytesIO(page.screenshot(clip=clip, animations="disabled"))).convert("RGB")


def strongest(image):
    """Per pixel, the largest of red, green and blue."""
    red, green, blue = image.split()
    return ImageChops.lighter(ImageChops.lighter(red, green), blue)


def weakest(image):
    """Per pixel, the smallest of red, green and blue."""
    red, green, blue = image.split()
    return ImageChops.darker(ImageChops.darker(red, green), blue)


def count_over(image, limit):
    return sum(strongest(image).histogram()[limit + 1:])


def luminance(rgb):
    channels = [c / 255 / 12.92 if c / 255 <= 0.04045 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast(a, b):
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def measure_contrast(page, selector):
    """Contrast between an element's letters and the pixels right behind them, or None if it cannot be measured.

    Drawing the words in black and then in white shows which pixels are letters, and how their real color comes out
    after any see-through layer on top. Drawing them transparent shows what is behind. Shadows stay, because they help
    people read."""
    info = page.evaluate(LETTERS_JS, selector)
    if not info["clip"] or info["alpha"] < 0.05:  # for example letters filled with a background image
        return None
    shots = []
    for color in ("transparent", "black", "white", "transparent"):
        page.evaluate(PAINT_JS, [selector, color])
        shots.append(take(page, info["clip"]))
    page.evaluate(PAINT_JS, [selector, None])
    behind, black, white, behind_again = shots
    if count_over(ImageChops.difference(behind, behind_again), SEEN_DIFFERENCE):
        return None  # something is moving behind the words
    # Letters have soft edges, sometimes colored ones. Only pixels covered in all three colors are solid letter.
    strength = weakest(ImageChops.difference(black, white))
    solid = strength.getextrema()[1] * 0.97  # at 0.9, background mixed into the edges made 4.6:1 measure as 4.4:1
    if solid < SEEN_DIFFERENCE:
        return None  # covered by something else
    layers, mask = [shot.tobytes() for shot in (behind, black, white)], strength.tobytes()
    colors = Counter(tuple(layer[i * 3:i * 3 + 3] for layer in layers) for i, v in enumerate(mask) if v >= solid)
    total = sum(colors.values())
    if total < LETTER_PIXELS:
        return None
    ratios = []
    for (background, dark, light), count in colors.items():
        drawn = [info["alpha"] * (d + (w - d) * c / 255) + (1 - info["alpha"]) * b
                 for c, b, d, w in zip(info["color"], background, dark, light, strict=True)]
        ratios.append((contrast(drawn, background), count))
    ratios.sort()
    so_far = 0
    for ratio, count in ratios:  # the worst 5% of the letters, so that a few stray pixels do not decide
        so_far += count
        if so_far >= total * 0.05:
            break
    failing = sum(count for r, count in ratios if r < info["needs"])
    return {"ratio": ratio, "needs": info["needs"], "failing": failing / total, "cut": info["cut"]}


def describe_contrast(measured):
    return (f"as low as {measured['ratio']:.1f}:1, needs {measured['needs']}:1; "
            f"too low for {measured['failing']:.0%} of the letters"
            + (" (measured only the part that fits on one screen)" if measured["cut"] else ""))


def open_toggle(page, i):
    """Open a menu by whichever way works, so that what is inside can be tried."""
    for action in ("Enter", "Space", "click"):
        state = page.evaluate(TOGGLE_STATE_JS, i)
        if state["open"]:
            return
        if action == "click":
            page.evaluate("(i) => __a11y.toggles[i].click()", i)
        else:
            page.evaluate(TOGGLE_FOCUS_JS, i)
            page.keyboard.press(action)
        wait_for_change(page, i, state)


def close_toggle(page, i):
    state = page.evaluate(TOGGLE_STATE_JS, i)
    if state["open"]:
        page.evaluate("(i) => __a11y.toggles[i].click()", i)
        wait_for_change(page, i, state)


def wait_for_change(page, i, before):
    """The state of a menu button once it changes, or after it has had time to."""
    for _ in range(8):
        page.wait_for_timeout(75)
        state = page.evaluate(TOGGLE_STATE_JS, i)
        if state["open"] != before["open"]:
            page.wait_for_timeout(250)  # let it finish opening
            return page.evaluate(TOGGLE_STATE_JS, i)
    return state


# ---------------------------------------------------------------- WAVE setup

def get_wave(browser_version):
    """Folder with the unpacked extension, downloading it from the Chrome Web Store if it is not there yet."""
    manifest = WAVE_FOLDER / "manifest.json"
    if not manifest.is_file():
        print(f"downloading the WAVE extension from the Chrome Web Store to {WAVE_FOLDER}\n"
              f"using it means agreeing to WAVE's terms: {WAVE_TERMS}", file=sys.stderr, flush=True)
        with urllib.request.urlopen(WAVE_URL.format(version=browser_version, id=WAVE_ID), timeout=60) as response:
            package = response.read()
        if package[:4] != b"Cr24":
            raise CheckError(f"the Chrome Web Store did not send an extension (HTTP {response.status}, "
                             f"{len(package)} bytes)")
        partial = WAVE_FOLDER.with_name("wave-partial")
        shutil.rmtree(partial, ignore_errors=True)
        with zipfile.ZipFile(io.BytesIO(package)) as files:
            files.extractall(partial)
        partial.rename(WAVE_FOLDER)
    return json.loads(manifest.read_text(encoding="utf-8"))["version"]


@contextlib.contextmanager
def open_wave(browser, args):
    """A second browser with WAVE in it: extensions only work in a browser of their own."""
    if not args.wave:
        yield None
        return
    version = get_wave(browser.version)
    size = inspect_page.DESKTOP
    context = browser.browser_type.launch_persistent_context(
        "", channel="chromium", headless=not args.headed, ignore_https_errors=args.insecure,
        viewport={"width": size["width"], "height": size["height"]},
        args=[f"--disable-extensions-except={WAVE_FOLDER}", f"--load-extension={WAVE_FOLDER}"])
    worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
    try:
        yield {"context": context, "worker": worker, "version": version}
    finally:
        context.close()


# ---------------------------------------------------------------- results

def group(findings):
    """[(level, rule, message, wcag), findings] in the order of LEVELS, most elements first."""
    groups = defaultdict(list)
    for f in findings:
        groups[f["level"], f["rule"], f["message"], f["wcag"]].append(f)
    return sorted(groups.items(), key=lambda g: (list(LEVELS).index(g[0][0]), -len(elements(g[1]))))


def elements(findings):
    """Each element once, with the sizes it was found at."""
    merged = {}
    for f in findings:
        merged.setdefault((f["element"], f["html"], f["detail"]), {})[f["size"]] = True
    return merged


def print_groups(groups, numbers, show_all, where=None):
    level = None
    for (this_level, rule, message, wcag), findings in groups:
        if this_level != level:
            level = this_level
            print(f"  {LEVELS[level]}:")
        number = len(numbers) + 1
        for f in findings:
            f["number"] = number
        numbers.append(number)
        sizes = ", ".join(dict.fromkeys(f["size"] for f in findings))
        pages = f" on {len(set().union(*(where[identity(f)] for f in findings)))} pages" if where else ""
        print(f"    {number}. {message} ({rule}{f', WCAG {wcag}' if wcag else ''}){pages} [{sizes}]")
        lines = list(dict.fromkeys(": ".join(filter(None, [element, detail])) for element, _, detail in
                                   elements(findings)))
        lines = [line for line in lines if line]
        for line in lines if show_all else lines[:ELEMENTS_SHOWN]:
            print(f"         {line}")
        if not show_all and len(lines) > ELEMENTS_SHOWN:
            print(f"         … {len(lines) - ELEMENTS_SHOWN} more; use --all, or see report.json")


def draw_marks(page):
    """Outline and number the findings on the screenshots. Saves only the pieces that have any."""
    for name, shot in page.shots.items():
        marked = [f for f in page.findings if f["size"] == name and f["box"] and f["box"][2] > 0 and f["box"][3] > 0]
        boxes = {}
        for f in marked:
            boxes.setdefault(tuple(round(v * shot["scale"]) for v in f["box"]), set()).add(f["number"])
        if not boxes:
            continue
        image = Image.open(page.folder / shot["file"]).convert("RGB")
        boxes = {(x, y, w, h): numbers for (x, y, w, h), numbers in boxes.items()
                 if x < image.width and y < image.height and x + w > 0 and y + h > 0}
        draw, font = ImageDraw.Draw(image), ImageFont.load_default(size=22)
        for (x, y, width, height), numbers in boxes.items():
            draw.rectangle((max(0, x - 4), max(0, y - 4), min(image.width - 1, max(x + 8, x + width + 4)),
                            min(image.height - 1, max(y + 8, y + height + 4))), outline=MARK, width=3)
            label = ",".join(map(str, sorted(numbers)))
            corner = (min(max(0, x - 4), image.width - 30), max(0, y - 30))
            draw.rectangle(draw.textbbox(corner, label, font=font), fill=MARK)
            draw.text(corner, label, fill="white", font=font)
        pieces, top = [], 0
        while True:
            bottom = min(top + inspect_page.SLICE_PX, image.height)
            if any(y - 30 < bottom and y + height + 4 > top for _, y, _, height in boxes):
                pieces.append((top, bottom))
            if bottom == image.height:
                break
            top = bottom - inspect_page.SLICE_OVERLAP_PX
        for n, (top, bottom) in enumerate(pieces, 1):
            file = f"{inspect_page.slug(name)}_marked_{n:0{len(str(len(pieces)))}}.png"
            image.crop((0, top, image.width, bottom)).save(page.folder / file)


def save_report(page, args):
    report = {"url": page.url, "tag": args.tag, "error": page.error,
              "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
              "settings": {"only": args.only, "within": args.within, "click": args.click, "hide": args.hide,
                           "sizes": [s["name"] for s in args.sizes]},
              "notes": page.notes, "facts": page.facts, "findings": page.findings}
    (page.folder / "report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")


def identity(f):
    return f["level"], f["rule"], f["element"], f["html"], f["detail"]


def print_results(pages, args):
    where = defaultdict(set)
    for page in pages:
        for f in page.findings:
            where[identity(f)].add(page.url)
    numbers = []
    shared = [f for page in pages for f in page.findings if len(where[identity(f)]) > 1]
    if shared:
        print("\nOn several pages:")
        print_groups(group(shared), numbers, args.all, where)
    for page in pages:
        print(f"\n{page.url}")
        if page.error:
            print(f"  FAILED: {page.error}")
        facts = page.facts
        done = [f"{n} tab stops ({size})" for size, n in facts.get("tab_stops", {}).items()]
        done += [f"{n} menus tried ({size})" for size, n in facts.get("menus", {}).items()]
        if "wave" in facts:
            wave = facts["wave"]
            done.append(f"WAVE {wave['version']}: {wave['error']} errors, {wave['contrast']} contrast errors, "
                        f"{wave['alert']} alerts, AIM score {wave['aim']}")
        if done:
            print(f"  {'; '.join(done)}")
        for note in page.notes:
            print(f"  note: {note}")
        own = [f for f in page.findings if len(where[identity(f)]) == 1]
        print_groups(group(own), numbers, args.all)
        if not own and not page.error:
            print("  nothing else found on this page" if page.findings else "  no problems found")
        draw_marks(page)
        save_report(page, args)
        print(f"  saved in {page.folder}/")
        for file in sorted(p.name for p in page.folder.iterdir()):
            print(f"    {file}")


def main():
    args = parse_args()
    pages = []
    with inspect_page.open_browser(args) as (browser, phone_options), open_wave(browser, args) as wave:
        for n, url in enumerate(args.urls, 1):
            print(f"[{n}/{len(args.urls)}] {url}", file=sys.stderr, flush=True)
            page = PageCheck(browser, phone_options, url, args, inspect_page.make_folder(args, url))
            page.run(wave)
            save_report(page, args)  # now, so an interrupted run over many pages keeps what it found
            pages.append(page)
    print_results(pages, args)
    if any(page.error for page in pages):
        return 2
    found = any(f["level"] in ("problem", "wave_error") for page in pages for f in page.findings)
    return 1 if found and args.fail_on_problems else 0


if __name__ == "__main__":
    sys.exit(main())
