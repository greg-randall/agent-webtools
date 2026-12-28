#!/usr/bin/env python3
"""Compare two versions of a page and list what really changed, ignoring things that only moved.

A and B can each be a URL, a local HTML file, a capture folder made by inspect_page.py, or a folder of such captures.
URLs are captured first, with animations frozen. Elements are matched by their text and images, so when something near
the top grows, the rest of the page is reported once as "moved down 20px" instead of as changed.

Each comparison gets its own folder, <out>/<time>_compare_<url>/, holding for each screen size:
    <size>_side-by-side.png   A on the left, B on the right, lined up, with changed areas outlined in magenta
    <size>_change_<N>.png     the readable pieces of that image that contain a change
and comparison.json, which holds every difference, plus the captures themselves in a/ and b/.

Examples:
    compare_pages.py http://localhost:8000/about https://example.com/about
    compare_pages.py captures/20260105-141502_before_localhost-8000 http://localhost:8000/
    compare_pages.py http://localhost:8000 https://example.com --paths-file paths.txt --hide ".countdown"

Exit code: 0 done, 1 differences found (only with --fail-on-changes), 2 a page could not be compared or bad arguments.
"""
import argparse
import difflib
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from PIL import Image, ImageChops, ImageDraw, ImageFont

INSPECT = Path(__file__).resolve().parents[2] / "inspect-page" / "scripts" / "inspect_page.py"
if not INSPECT.is_file():
    sys.exit(f"compare_pages.py needs the inspect-page tool next to it; not found: {INSPECT}")
sys.path.insert(0, str(INSPECT.parent))
import inspect_page

LINES_SHOWN = 15  # per section on screen; comparison.json always has everything
TEXT_SHOWN = 70
MOVE_TOLERANCE_PX = 1  # rounding, not a change
BLUR = 4  # pixels are averaged in blocks this size first, which evens out photo compression
COLOR_TOLERANCE = 16  # of 255, after averaging
CELL = 8  # blurred pixels per side of one cell of the change map
CELL_MINIMUM = 8  # of 255: a cell counts as changed when about 3% of it did
LABEL_PX = 40
GAP_PX = 16
MARK = (255, 0, 200)


# ---------------------------------------------------------------- captures

def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("a", metavar="A", help="first version: URL, HTML file or capture folder")
    parser.add_argument("b", metavar="B", help="second version: URL, HTML file or capture folder")
    parser.add_argument("--paths-file", metavar="FILE",
                        help="compare many pages: A and B are site addresses, and FILE lists paths, one per line")
    parser.add_argument("--ignore-param", action="append", default=[], metavar="NAME",
                        help="treat addresses that differ only in this URL parameter as the same, e.g. preview for "
                             "?preview=1, when pairing pages and comparing links; repeatable")
    parser.add_argument("--all", action="store_true", help=f"print every line, not the first {LINES_SHOWN} per section")
    parser.add_argument("--out", default="captures", metavar="DIR", help="parent folder (default: captures)")
    parser.add_argument("--tag", help="label to put in the folder name")
    parser.add_argument("--fail-on-changes", action="store_true", help="exit 1 if anything differs")

    capture = parser.add_argument_group("capturing URLs (see inspect_page.py --help)")
    capture.add_argument("--desktop", action="store_true")
    capture.add_argument("--mobile", action="store_true")
    capture.add_argument("--size", action="append", type=inspect_page.parse_size, default=[], metavar="WxH")
    capture.add_argument("--click", action="append", default=[], metavar="SELECTOR")
    capture.add_argument("--hide", action="append", default=[], metavar="SELECTOR",
                         help="blank out parts that differ every time, e.g. a countdown")
    capture.add_argument("--browser", choices=["chromium", "chrome", "camoucat"], default="chromium")
    capture.add_argument("--settle", type=float, default=1.0, metavar="SEC")
    capture.add_argument("--timeout", type=float, default=60.0, metavar="SEC")
    capture.add_argument("--insecure", action="store_true")

    args = parser.parse_args()
    args.paths = None
    if args.paths_file:
        if Path(args.a).exists() or Path(args.b).exists():
            parser.error("--paths-file needs A and B to be site addresses")
        try:
            lines = Path(args.paths_file).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            parser.error(f"cannot read --paths-file: {exc}")
        args.paths = [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
        if not args.paths:
            parser.error("--paths-file has no paths in it")
    return args


def drop_params(url, names):
    """The address without the named URL parameters. Everything else stays exactly as it was."""
    if not names or "?" not in url:
        return url
    address, mark, fragment = url.partition("#")
    path, _, query = address.partition("?")
    kept = [part for part in query.split("&") if part.split("=")[0] not in names]
    return path + ("?" + "&".join(kept) if kept else "") + mark + fragment


def join_path(base, path):
    """A page of a site. The site address can carry a query, such as https://example.com/?preview=1."""
    site, _, query = base.partition("?")
    url = site.rstrip("/") + "/" + path.lstrip("/")
    return url + ("&" if "?" in url else "?") + query if query else url


def page_key(url, ignore=()):
    parsed = urlparse(drop_params(url, ignore))
    return (parsed.path.rstrip("/") or "/") + (f"?{parsed.query}" if parsed.query else "")


def load_captures(folder):
    """[(folder, report)] for one capture, or for every capture inside a folder, newest last."""
    files = [folder / "report.json"] if (folder / "report.json").is_file() else sorted(folder.glob("*/report.json"))
    return [(f.parent, json.loads(f.read_text(encoding="utf-8"))) for f in files]


def start_capture(args, urls, sizes, out):
    command = [sys.executable, str(INSPECT), *urls, "--out", str(out), "--only", "screenshots", "--no-slices",
               "--freeze-animations", "--browser", args.browser, "--settle", str(args.settle),
               "--timeout", str(args.timeout), *sizes]
    for option in ("click", "hide"):
        for selector in getattr(args, option):
            command += [f"--{option}", selector]
    if args.insecure:
        command.append("--insecure")
    return subprocess.Popen(command, stdout=subprocess.PIPE, text=True)


def size_options(args, folder_captures):
    chosen = [f"--{name}" for name in ("desktop", "mobile") if getattr(args, name)]
    chosen += [part for size in args.size for part in ("--size", size["name"])]
    if not chosen and folder_captures:  # capture the live side at the sizes the folder has
        names = dict.fromkeys(run["name"] for _, report in folder_captures for run in report["runs"])
        for name in names:
            chosen += [f"--{name}"] if name in ("desktop", "mobile") else ["--size", name]
    return chosen


def get_pairs(args, root):
    """[(capture A, capture B)] for every page to compare, capturing URLs first."""
    sides, jobs = {}, {}
    for side in ("a", "b"):
        value = getattr(args, side)
        if Path(value).is_dir():
            sides[side] = load_captures(Path(value))
            if not sides[side]:
                sys.exit(f"no captures (report.json) found in {value}")
    for side in ("a", "b"):
        if side not in sides:
            base = getattr(args, side)
            urls = [join_path(base, p) for p in args.paths] if args.paths else [base]
            others = sides.get("b" if side == "a" else "a")
            jobs[side] = (start_capture(args, urls, size_options(args, others), root / side),
                          [inspect_page.full_url(u) for u in urls])
    for side, (process, urls) in jobs.items():
        output, _ = process.communicate()
        captures = load_captures(root / side) if (root / side).is_dir() else []
        by_url = {report["url"]: (folder, report) for folder, report in captures}
        if len(by_url) < len(set(urls)):
            sys.exit(f"capturing {side.upper()} failed:\n{output}")
        sides[side] = [by_url[u] for u in urls]
    if jobs.keys() == {"a", "b"} or len(sides["a"]) == len(sides["b"]) == 1:
        return list(zip(sides["a"], sides["b"], strict=True))

    by_key = {side: {page_key(report["url"], args.ignore_param): (folder, report) for folder, report in sides[side]}
              for side in sides}
    for side, label in (("a", "B"), ("b", "A")):
        if len(by_key[side]) < len(sides[side]):
            print(f"note: {side.upper()} has several captures of some pages; using the newest of each")
        for key in by_key[side].keys() - by_key["b" if side == "a" else "a"].keys():
            print(f"note: {key} has no match in {label}; skipped")
    shared = [key for key in by_key["a"] if key in by_key["b"]]
    if not shared:
        sys.exit("A and B have no pages in common")
    return [(by_key["a"][key], by_key["b"][key]) for key in shared]


# ---------------------------------------------------------------- elements

class Page:
    """One side of a comparison at one screen size."""

    def __init__(self, folder, report, run, hosts, ignore_params):
        self.folder, self.run, self.ignore_params = folder, run, ignore_params
        parsed = urlparse(run.get("final_url") or report["url"])
        self.hosts = [host for host in hosts if host]
        # Links and images are compared without the site address, so dev and live versions of a page match.
        self.origins = [f"{parsed.scheme}://{parsed.netloc}"]
        if parsed.scheme == "file":
            self.origins = [report["url"].rsplit("/", 1)[0]]
        elif parsed.scheme == "https":
            self.origins.append(f"http://{parsed.netloc}")
        data = json.loads((folder / f"{run['name']}_elements.json").read_text(encoding="utf-8"))
        self.elements, self.styles = data["elements"], data["styles"]
        for e in self.elements:
            e["src"] = self.local(e["src"]).split("?")[0]
            e["href"] = drop_params(self.local(e["href"]), ignore_params)
        self.styles = [{k: self.local(v) for k, v in style.items()} for style in self.styles]
        shot = run["screenshots"].get("full")
        self.image = Image.open(folder / shot).convert("RGB") if shot else None
        self.scale = self.image.width / run["page_width"] if shot else 1

    def local(self, text):
        for origin in self.origins:
            text = text.replace(origin, "")
        # Subdomains too: links to shop.localhost:8000 on dev and shop.example.com on live are the same link. Both
        # sides get the same treatment, because a dev page can also link to the live site.
        for host in self.hosts:
            text = re.sub(rf"https?://([\w.-]+\.)?{re.escape(host)}(?![\w.-])",
                          lambda m: f"//{m[1] or ''}{self.hosts[-1]}", text)
        return text

    def box(self, i):
        """Element box in screenshot pixels: left, top, right, bottom, kept inside the picture."""
        x, y, w, h = self.elements[i]["box"]
        left, top = (max(0, round(v * self.scale)) for v in (x, y))
        right, bottom = round((x + w) * self.scale), round((y + h) * self.scale)
        return left, top, max(left, min(right, self.image.width)), max(top, min(bottom, self.image.height))


def image_name(src):
    """File name without what sites add when they resize or convert an image: photo-300x200.jpg.webp -> photo.jpg"""
    file = re.sub(r"(\.(?:jpe?g|png|gif))\.(?:webp|avif)$", r"\1", Path(src).name, flags=re.IGNORECASE)
    return re.sub(r"-\d+x\d+(?=\.\w+$)", "", file)


def content(e):
    return e["text"] or image_name(e["src"])


MATCH_KEYS = [
    lambda e: (e["tag"], content(e), e["id"], e["classes"]),
    lambda e: (e["tag"], content(e) or (e["id"], e["classes"])),
    lambda e: (e["tag"], e["id"], e["classes"]),
    lambda e: e["tag"],
]


def match_elements(a, b):
    """Pairs of indexes. Like a text diff: exact matches first, then looser ones inside the gaps that are left."""
    pairs, todo = [], [(0, len(a), 0, len(b), 0)]
    while todo:
        a0, a1, b0, b1, level = todo.pop()
        if a0 == a1 or b0 == b1 or level == len(MATCH_KEYS):
            continue
        key = MATCH_KEYS[level]
        matcher = difflib.SequenceMatcher(None, [key(e) for e in a[a0:a1]], [key(e) for e in b[b0:b1]], autojunk=False)
        end_a, end_b = a0, b0
        for i, j, size in matcher.get_matching_blocks():
            todo.append((end_a, a0 + i, end_b, b0 + j, level + 1))
            pairs += [(a0 + i + k, b0 + j + k) for k in range(size)]
            end_a, end_b = a0 + i + size, b0 + j + size
    return sorted(pairs)


def shorten(text):
    return text if len(text) <= TEXT_SHOWN else text[:TEXT_SHOWN].rstrip() + "…"


def name(e):
    label = e["tag"]
    if e["id"]:
        label += f"#{e['id']}"
    elif e["classes"]:
        label += "." + e["classes"].split()[0]
    return f'{label} "{shorten(content(e))}"' if content(e) else label


def pixels(value, more, less):
    return f"{abs(value):g}px {more if value > 0 else less}"


def compare_elements(a, b, pairs):
    """Differences between matched elements, leaving out those that only follow from another one listed."""
    to_b, to_a = dict(pairs), {j: i for i, j in pairs}
    removed = [i for i in range(len(a.elements)) if i not in to_b]
    added = [j for j in range(len(b.elements)) if j not in to_a]

    styles, sizes = {}, {}
    for i, j in pairs:
        old, new = a.styles[a.elements[i]["style"]], b.styles[b.elements[j]["style"]]
        styles[i] = {p: (old[p], new[p]) for p in old if old[p] != new[p]}
        sizes[i] = [round(q - p, 1) for p, q in zip(a.elements[i]["box"][2:], b.elements[j]["box"][2:], strict=True)]

    changes = {}
    for i, j in pairs:
        old, new = a.elements[i], b.elements[j]
        parent = old["parent"]
        same_parent = parent is not None and to_b.get(parent) == new["parent"]
        change = {}
        for field in ("text", "src", "href", "alt"):
            same_image = field == "src" and str(Path(old["src"]).parent) == str(Path(new["src"]).parent) \
                and image_name(old["src"]) == image_name(new["src"])
            if old[field] != new[field] and not same_image:
                change[field] = (old[field], new[field])
        for prop, values in styles[i].items():
            from_parent = same_parent and prop in inspect_page.INHERITED_STYLES and styles[parent].get(prop) == values
            if not from_parent:
                change[prop] = values
        width = sizes[i][0]
        if abs(width) > MOVE_TOLERANCE_PX and not (same_parent and abs(sizes[parent][0]) > MOVE_TOLERANCE_PX):
            change["width"] = width
        if change:
            changes[i] = change

    # A box that grew because of something inside it is not news. Mark every ancestor of a change.
    contains_change = set()

    def mark_ancestors(i):
        while i is not None and i not in contains_change:
            contains_change.add(i)
            i = a.elements[i]["parent"]
    for i in [*changes, *removed, *(i for i in sizes if abs(sizes[i][1]) > MOVE_TOLERANCE_PX)]:
        mark_ancestors(a.elements[i]["parent"])
    for j in added:
        while j is not None and j not in to_a:
            j = b.elements[j]["parent"]
        if j is not None:
            mark_ancestors(to_a[j])
    for i, (_, height) in sizes.items():
        if abs(height) > MOVE_TOLERANCE_PX and i not in contains_change:
            changes.setdefault(i, {})["height"] = height

    moved = defaultdict(list)
    for i, j in pairs:
        dx, dy = (round(q - p) for p, q in zip(a.elements[i]["box"][:2], b.elements[j]["box"][:2], strict=True))
        if content(a.elements[i]) and (abs(dx) > MOVE_TOLERANCE_PX or abs(dy) > MOVE_TOLERANCE_PX):
            moved[dx, dy].append(i)
    return {"changes": changes, "moved": moved,
            "removed": [i for i in removed if a.elements[i]["parent"] not in set(removed)],
            "added": [j for j in added if b.elements[j]["parent"] not in set(added)]}


def describe_change(change):
    parts = []
    for key, value in change.items():
        if key == "width":
            parts.append(pixels(value, "wider", "narrower"))
        elif key == "height":
            parts.append(pixels(value, "taller", "shorter"))
        elif key in ("text", "alt"):
            old, new = (f'"{shorten(v)}"' if v else "(none)" for v in value)
            parts.append(f"{key} {old} → {new}")
        else:
            old, new = (shorten(v) or "(none)" for v in value)
            parts.append(f"{'link' if key == 'href' else key} {old} → {new}")
    return "; ".join(parts)


# ---------------------------------------------------------------- pictures

def choose_shifts(a, b, pairs):
    """How far each part of the page moved, in screenshot pixels: [(top, bottom, shift)] down page A.

    Every matched piece of content votes for its own shift. Columns can move by different amounts, so switching
    between shifts has a cost, and the path with the best total wins.
    """
    votes = []
    for i, j in pairs:
        if content(a.elements[i]):
            (left, top, right, bottom), other = a.box(i), b.box(j)
            if bottom > top and abs((bottom - top) - (other[3] - other[1])) <= 1:
                votes.append((top, bottom, other[1] - top, right - left))
    votes.sort()
    switch_cost = a.image.width * 0.3
    best = {0: 0.0}  # shift: score so far
    came_from = []
    for _, _, shift, weight in votes:
        top_shift = max(best, key=best.get)
        step = {}
        for s in {*best, shift}:
            stay, switch = best.get(s, float("-inf")), best[top_shift] - switch_cost
            step[s] = s if stay >= switch else top_shift
            best[s] = max(stay, switch)
        best[shift] += weight
        came_from.append(step)
    shift = max(best, key=best.get)
    path = []
    for step in reversed(came_from):
        path.append(shift)
        shift = step[shift]
    runs = []
    for (top, bottom, own_shift, _), shift in zip(votes, reversed(path), strict=True):
        if own_shift != shift:
            continue
        if runs and runs[-1][2] == shift:
            runs[-1][1] = max(runs[-1][1], bottom)
        elif not runs or top >= runs[-1][1]:
            runs.append([top, bottom, shift])
    return runs


def line_up(a, b, runs):
    """[(top in A, rows from A, top in B, rows from B)], covering both pictures from top to bottom."""
    width = min(a.image.width, b.image.width)
    rows_a, rows_b = ([hash(data[y:y + width * 3]) for y in range(0, len(data), width * 3)]
                      for data in (side.image.crop((0, 0, width, side.image.height)).tobytes() for side in (a, b)))
    blocks, end_a, end_b = [], 0, 0
    stops = [*runs, [len(rows_a), len(rows_a), len(rows_b) - len(rows_a)]]
    shift_now = 0
    for top, bottom, shift in stops:
        start_a = max(top, end_a, end_b - shift)
        if start_a > len(rows_a) or start_a + shift > len(rows_b):
            continue
        start_b = start_a + shift
        if shift != shift_now:
            # Somewhere between these two parts, rows were added or removed. Identical rows on either side narrow it.
            first_a, first_b = end_a, end_b
            while end_a < start_a and end_b < start_b and rows_a[end_a] == rows_b[end_b]:
                end_a, end_b = end_a + 1, end_b + 1
            while start_a > end_a and start_b > end_b and rows_a[start_a - 1] == rows_b[start_b - 1]:
                start_a, start_b = start_a - 1, start_b - 1
            blocks.append((first_a, end_a - first_a, first_b, end_b - first_b))
            blocks.append((end_a, start_a - end_a, end_b, start_b - end_b))
        else:
            blocks.append((end_a, start_a - end_a, end_b, start_b - end_b))
        end = max(start_a, min(bottom, len(rows_a), len(rows_b) - shift))
        blocks.append((start_a, end - start_a, start_b, end - start_a))
        end_a, end_b, shift_now = end, end + shift, shift
    blocks.append((end_a, len(rows_a) - end_a, end_b, len(rows_b) - end_b))
    return [block for block in blocks if block[1] or block[3]]


def lay_out(image, spans, width, total):
    """The picture with room left where only the other page has rows. Returns it and a function from rows in the
    picture to rows in the layout. The room is filled with the neighbouring edge color, so blank space matches."""
    canvas = Image.new("RGB", (width, total), "white")
    for top, rows, at, space in spans:
        if rows:
            canvas.paste(image.crop((0, top, min(width, image.width), top + rows)), (0, at))
        if space > rows and image.height:
            near = min(max(top + rows - 1, 0), image.height - 1)
            canvas.paste(image.getpixel((0, near)), (0, at + rows, width, at + space))

    def place(y):
        for top, rows, at, _ in spans:
            if y < top + rows:
                return at + max(0, y - top)
        return total
    return canvas, place


def change_map(a, b):
    """Small grayscale picture, one pixel per cell, white where the two pictures differ."""
    difference = ImageChops.difference(a.reduce(BLUR), b.reduce(BLUR))
    red, green, blue = difference.split()
    strongest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    changed = strongest.point(lambda v: 255 if v > COLOR_TOLERANCE else 0)
    return changed.reduce(CELL).point(lambda v: 255 if v >= CELL_MINIMUM else 0)


def looks_same(a, i, b, j):
    """True when two matched elements look alike, wherever they are on the page."""
    box_a, box_b = a.box(i), b.box(j)
    width, height = (min(box_a[k + 2] - box_a[k], box_b[k + 2] - box_b[k]) for k in (0, 1))
    if not width or not height or any(abs((box_a[k + 2] - box_a[k]) - (box_b[k + 2] - box_b[k])) > 2 for k in (0, 1)):
        return False
    crop_a = a.image.crop((box_a[0], box_a[1], box_a[0] + width, box_a[1] + height))
    for dx, dy in ((0, 0), (0, 1), (0, -1), (1, 0), (-1, 0)):  # moving by part of a pixel redraws text one pixel off
        left, top = box_b[0] + dx, box_b[1] + dy
        if not change_map(crop_a, b.image.crop((left, top, left + width, top + height))).getbbox():
            return True
    return False


def find_regions(cells):
    """Boxes around touching white cells, in cell units."""
    width, height = cells.size
    data = cells.tobytes()
    left_to_visit = {(i % width, i // width) for i, v in enumerate(data) if v}
    regions = []
    while left_to_visit:
        stack = [left_to_visit.pop()]
        xs, ys = [], []
        while stack:
            x, y = stack.pop()
            xs.append(x)
            ys.append(y)
            for near in [(x + dx, y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)]:
                if near in left_to_visit:
                    left_to_visit.remove(near)
                    stack.append(near)
        regions.append((min(xs), min(ys), max(xs) + 1, max(ys) + 1))
    return sorted(regions, key=lambda r: (r[1], r[0])), width, height


def overlap(p, q):
    return max(0, min(p[2], q[2]) - max(p[0], q[0])) * max(0, min(p[3], q[3]) - max(p[1], q[1]))


def area(box):
    return (box[2] - box[0]) * (box[3] - box[1])


def compare_pictures(a, b, pairs, found, size, out, labels):
    """Outlines and saves the changed areas. Returns (percent changed, areas not explained by a listed change,
    number of readable pieces saved)."""
    blocks = line_up(a, b, choose_shifts(a, b, pairs))
    spans, total = {"a": [], "b": []}, 0
    for top_a, count_a, top_b, count_b in blocks:
        space = max(count_a, count_b)
        spans["a"].append((top_a, count_a, total, space))
        spans["b"].append((top_b, count_b, total, space))
        total += space
    width = max(a.image.width, b.image.width)
    canvas_a, place_a = lay_out(a.image, spans["a"], width, total)
    canvas_b, place_b = lay_out(b.image, spans["b"], width, total)

    def placed(side, place, i):
        left, top, right, bottom = side.box(i)
        return left, place(top), right, place(max(top, bottom - 1)) + 1

    cells = change_map(canvas_a, canvas_b)
    unit = BLUR * CELL
    if cells.getbbox():
        # Columns can move separately, so pieces that look the same in their own places are not changes.
        draw = ImageDraw.Draw(cells)
        for i, j in pairs:
            if content(a.elements[i]):
                boxes = [placed(a, place_a, i), placed(b, place_b, j)]
                grid = [(x0 // unit, y0 // unit, (x1 - 1) // unit, (y1 - 1) // unit) for x0, y0, x1, y1 in boxes]
                if any(cells.crop((x0, y0, x1 + 1, y1 + 1)).getbbox() for x0, y0, x1, y1 in grid) \
                        and looks_same(a, i, b, j):
                    for box in grid:
                        draw.rectangle(box, fill=0)
    regions, cells_wide, cells_high = find_regions(cells)
    percent = 100 * sum(1 for v in cells.tobytes() if v) / (cells_wide * cells_high)
    regions = [(x0 * unit, y0 * unit, min(x1 * unit, width), min(y1 * unit, total)) for x0, y0, x1, y1 in regions]

    to_b = dict(pairs)
    only_a = [placed(a, place_a, i) for i in found["removed"]]
    only_b = [placed(b, place_b, j) for j in found["added"]]

    def in_cells(box):
        return box[0] // unit * unit, box[1] // unit * unit, -(-box[2] // unit) * unit, -(-box[3] // unit) * unit
    new_or_gone = [in_cells(box) for box in only_a + only_b]
    changed = [in_cells(box) for i in found["changes"] for box in (placed(a, place_a, i), placed(b, place_b, to_b[i]))]
    unexplained = []
    for region in regions:
        # A change to something huge, such as the page background, does not explain a small area inside it.
        part = cells.crop(tuple(v // unit for v in (region[0], region[1], region[2] + unit - 1, region[3] + unit - 1)))
        before = part.histogram()[255]
        for x0, y0, x1, y1 in new_or_gone + [box for box in changed if area(box) <= 4 * area(region)]:
            x0, x1, y0, y1 = (v // unit for v in (x0 - region[0], x1 - region[0], y0 - region[1], y1 - region[1]))
            if x1 > 0 and y1 > 0 and x0 < part.width and y0 < part.height:
                part.paste(0, (max(x0, 0), max(y0, 0), min(x1, part.width), min(y1, part.height)))
        if part.histogram()[255] > before / 4:
            inside = [(area(box), i) for i in range(len(a.elements))
                      if overlap(box := placed(a, place_a, i), region) >= area(region) / 2]
            element = a.elements[min(inside)[1]] if inside else None
            middle = (region[1] + region[3]) / 2
            row = next((top + min(middle - at, rows) for top, rows, at, space in spans["a"] if middle < at + space), 0)
            unexplained.append({"inside": name(element) if element else "page", "y": round(row / a.scale),
                                "width": round((region[2] - region[0]) / a.scale),
                                "height": round((region[3] - region[1]) / a.scale)})

    sheet = Image.new("RGB", (width * 2 + GAP_PX, total), (120, 120, 120))
    sheet.paste(canvas_a, (0, 0))
    sheet.paste(canvas_b, (width + GAP_PX, 0))
    draw = ImageDraw.Draw(sheet)
    marks = [(box, 0) for box in regions + only_a] + [(box, width + GAP_PX) for box in regions + only_b]
    for (x0, y0, x1, y1), offset in marks:
        draw.rectangle((offset + max(0, x0 - 3), max(0, y0 - 3), offset + min(width, x1 + 3) - 1,
                        min(total, y1 + 3) - 1), outline=MARK, width=4)
    save_labelled(sheet, labels, width, out / f"{size}_side-by-side.png")
    pieces, top = [], 0
    while True:
        bottom = min(top + inspect_page.SLICE_PX, total)
        if any(box[1] < bottom and box[3] > top for box, _ in marks):
            pieces.append((top, bottom))
        if bottom == total:
            break
        top = bottom - inspect_page.SLICE_OVERLAP_PX
    for n, (top, bottom) in enumerate(pieces, 1):
        save_labelled(sheet.crop((0, top, sheet.width, bottom)), labels, width,
                      out / f"{size}_change_{n:0{len(str(len(pieces)))}}.png")
    return percent, unexplained, len(pieces)


def save_labelled(sheet, labels, width, path):
    picture = Image.new("RGB", (sheet.width, sheet.height + LABEL_PX), "white")
    picture.paste(sheet, (0, LABEL_PX))
    draw, font = ImageDraw.Draw(picture), ImageFont.load_default(size=24)
    draw.text((8, 6), f"A  {labels[0]}", fill="black", font=font)
    draw.rectangle((width, 0, sheet.width, LABEL_PX), fill="white")
    draw.text((width + GAP_PX + 8, 6), f"B  {labels[1]}", fill="black", font=font)
    picture.save(path)


# ---------------------------------------------------------------- one page

def same_page_twice(capture_a, capture_b, run_a, run_b):
    """Where both sides ended up, if two different addresses led to the same one."""
    asked, ended = [{address.rstrip("/") for address in pair} for pair in (
        (capture_a[1]["url"], capture_b[1]["url"]), (run_a.get("final_url") or "", run_b.get("final_url") or ""))]
    return run_a["final_url"] if len(asked) == 2 and len(ended) == 1 and ended != {""} else None


def compare_run(capture_a, capture_b, run_a, run_b, out, ignore_params=()):
    """Compare one page at one size. Returns {"name", "sections": {title: [lines]}, "percent", "notes", "error"}."""
    size = run_a["name"]
    result = {"name": size, "sections": {}, "percent": None, "pieces": 0, "notes": [], "error": None}
    for label, run in (("A", run_a), ("B", run_b)):
        if run["error"]:
            result["error"] = f"{label} could not be loaded: {run['error']}"
            return result
    same = same_page_twice(capture_a, capture_b, run_a, run_b)
    if same:
        result["error"] = f"A and B both ended up at {same}, so there was only one page to compare. Check the redirect"
        return result
    for label, (_, report), run in (("A", capture_a, run_a), ("B", capture_b, run_b)):
        if (run.get("final_url") or report["url"]).rstrip("/") != report["url"].rstrip("/"):
            result["notes"].append(f"{label} ended up at {run['final_url']}")
    for label, (folder, _) in (("A", capture_a), ("B", capture_b)):
        if not (folder / f"{size}_elements.json").is_file():
            result["error"] = f"{label} has no {size}_elements.json; capture it again with the current inspect_page.py"
            return result
    if run_a.get("status") != run_b.get("status"):
        result["notes"].append(f"A answered HTTP {run_a.get('status')}, B answered HTTP {run_b.get('status')}")
    hosts = [urlparse(run.get("final_url") or capture[1]["url"]).netloc
             for capture, run in ((capture_a, run_a), (capture_b, run_b))]
    a, b = Page(*capture_a, run_a, hosts, ignore_params), Page(*capture_b, run_b, hosts, ignore_params)
    pairs = match_elements(a.elements, b.elements)
    found = compare_elements(a, b, pairs)

    looks = []
    if a.image and b.image and abs(a.scale - b.scale) < 0.01:
        labels = (capture_a[1]["url"], capture_b[1]["url"])
        result["percent"], looks, result["pieces"] = compare_pictures(a, b, pairs, found, size, out, labels)
    else:
        result["notes"].append("no matching full-page screenshots, so only text, styles and positions were compared")

    grouped = defaultdict(list)
    for i, change in found["changes"].items():
        grouped[describe_change(change)].append(name(a.elements[i]))
    sections = result["sections"]
    sections["changed"] = [f"{count_names(names)}: {what}" for what, names in grouped.items()]
    for title, side, indexes in (("only in A", a, found["removed"]), ("only in B", b, found["added"])):
        sections[title] = [describe_subtree(side, i) for i in indexes]
    sections["looks different, cause not found"] = [
        f"{r['width']}x{r['height']}px area at {r['y']}px down, in {r['inside']}" for r in looks]
    lines_a, lines_b = ([" ".join(drop_params(word, ignore_params) for word in side.local(line).split(" "))
                         for line in inspect_page.problem_lines(side.run)] for side in (a, b))
    sections["new problems in B"] = list((Counter(lines_b) - Counter(lines_a)).elements())
    sections["problems only in A"] = list((Counter(lines_a) - Counter(lines_b)).elements())
    sections["moved only"] = []
    for (dx, dy), indexes in sorted(found["moved"].items(), key=lambda item: -len(item[1])):
        ways = [pixels(dy, "down", "up")] if dy else []
        ways += [pixels(dx, "right", "left")] if dx else []
        sections["moved only"].append(f"{' and '.join(ways)}: {count_names([name(a.elements[i]) for i in indexes])}")
    return result


def count_names(names):
    return names[0] if len(names) == 1 else f"{len(names)} elements, first {names[0]}"


def describe_subtree(side, top):
    """An added or removed element, with the first text or image inside it when it has none of its own."""
    element = side.elements[top]
    if content(element):
        return name(element)
    inside = {top}
    for i in range(top + 1, len(side.elements)):
        if side.elements[i]["parent"] in inside:
            inside.add(i)
            if content(side.elements[i]):
                return f"{name(element)} containing {name(side.elements[i])}"
    return name(element)


def compare_page(capture_a, capture_b, out, ignore_params=()):
    (_, report_a), (_, report_b) = capture_a, capture_b
    out.mkdir(parents=True, exist_ok=True)
    runs_b = {run["name"]: run for run in report_b["runs"]}
    results = [compare_run(capture_a, capture_b, run, runs_b[run["name"]], out, ignore_params)
               for run in report_a["runs"] if run["name"] in runs_b]
    notes = []
    skipped = {run["name"] for run in report_a["runs"]} ^ set(runs_b)
    if skipped:
        notes.append(f"captured on one side only, skipped: {', '.join(sorted(skipped))}")
    settings = [report.get("settings", {}) for report in (report_a, report_b)]
    for key in sorted(settings[0].keys() | settings[1].keys()):
        values = [s.get(key) for s in settings]
        if values[0] != values[1]:
            notes.append(f"captured with different settings, which can look like a change: {key} "
                         f"was {values[0]} for A and {values[1]} for B")
    if not results:
        notes.append("no screen size in common")
    page = {"a": report_a["url"], "b": report_b["url"], "notes": notes, "sizes": results}
    (out / "comparison.json").write_text(json.dumps(page, indent=1, ensure_ascii=False), encoding="utf-8")
    return page


def is_different(result):
    return any(result["sections"].values())


def print_page(page, out, show_all):
    print(f"\nA: {page['a']}\nB: {page['b']}")
    for note in page["notes"]:
        print(f"  note: {note}")
    results = page["sizes"]
    for result in results:
        if result["error"]:
            print(f"  {result['name']}: FAILED: {result['error']}")
            continue
        percent = result["percent"]
        looks = "" if percent is None else f" ({percent:.1f}% of the picture changed)" if percent else ""
        print(f"  {result['name']}: {'differences found' + looks if is_different(result) else 'no differences found'}")
        for note in result["notes"]:
            print(f"    note: {note}")
    titles = dict.fromkeys(title for result in results for title in result["sections"])
    for title in titles:
        merged = inspect_page.merge_by_size(results, lambda r, t=title: r["sections"].get(t, []))
        if not merged:
            continue
        print(f"  {title}:")
        lines = [f"    - {line} [{sizes}]" for line, sizes in merged.items()]
        shown = lines if show_all else lines[:LINES_SHOWN]
        print("\n".join(shown))
        if len(shown) < len(lines):
            print(f"    … {len(lines) - len(shown)} more; use --all, or see comparison.json")
    print(f"  saved in {out}/")
    for file in sorted(p.name for p in out.iterdir() if p.is_file()):
        print(f"    {file}")


def print_ranking(pages, outs):
    """Most changed first, for many pages."""
    def score(page):
        return (any(r["error"] for r in page["sizes"]),
                max((r["percent"] or 0 for r in page["sizes"]), default=0),
                sum(len(lines) for r in page["sizes"] for lines in r["sections"].values()))
    same = 0
    print(f"\n{len(pages)} pages compared, most changed first:")
    for page, out in sorted(zip(pages, outs, strict=True), key=lambda item: score(item[0]), reverse=True):
        failed, percent, count = score(page)
        if not failed and not count and page["sizes"]:
            same += 1
            continue
        state = "FAILED" if failed or not page["sizes"] else f"{percent:5.1f}% of picture, {count} differences"
        print(f"  {state}  {page_key(page['a'])}  ({out.name}/)")
    if same:
        print(f"  {same} with no differences")


def main():
    args = parse_args()
    anchor = args.a if not Path(args.a).is_dir() else args.b if not Path(args.b).is_dir() else None
    url = inspect_page.full_url(anchor) if anchor else load_captures(Path(args.a))[0][1]["url"] \
        if load_captures(Path(args.a)) else "folder:///"
    root = inspect_page.make_folder(SimpleNamespace(out=args.out, tag=f"compare {args.tag or ''}".strip()), url)
    pairs = get_pairs(args, root)
    pages, outs = [], []
    for n, (capture_a, capture_b) in enumerate(pairs, 1):
        print(f"[{n}/{len(pairs)}] comparing {capture_a[1]['url']}", file=sys.stderr, flush=True)
        key = re.sub(r"[^A-Za-z0-9._]+", "-", page_key(capture_a[1]["url"])).strip("-")[:100] or "home"
        out = root if len(pairs) == 1 else root / f"{n:0{len(str(len(pairs)))}}_{key}"
        pages.append(compare_page(capture_a, capture_b, out, args.ignore_param))
        outs.append(out)
        print_page(pages[-1], out, args.all)
    if len(pages) > 1:
        print_ranking(pages, outs)
    results = [r for page in pages for r in page["sizes"]]
    if any(r["error"] for r in results) or not all(page["sizes"] for page in pages):
        return 2
    return 1 if args.fail_on_changes and any(map(is_different, results)) else 0


if __name__ == "__main__":
    sys.exit(main())
