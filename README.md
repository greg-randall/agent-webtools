# agent-webtools

Web development tools for coding agents, and for people. Each tool is an ordinary command-line script with a short
`SKILL.md` that tells an agent when and how to use it.

| Tool | What it does |
|---|---|
| [`inspect-page`](skills/inspect-page/) | Opens pages at desktop and phone sizes, takes screenshots, and lists problems: JavaScript and console errors, failed requests, broken images, videos and fonts, and sideways scrolling |
| [`compare-pages`](skills/compare-pages/) | Compares two versions of a page, such as before and after a change or dev and production. Lists what changed, separately from what only moved, with the changed areas outlined |

## Install

Needs Python 3.10 or newer.

```
python3 -m pip install -r requirements.txt
python3 -m playwright install chromium
```

`--browser camoufox` also needs `python3 -m pip install camoufox` and `python3 -m camoufox fetch`.

To let an agent use a tool, link or copy its folder from `skills/` into the agent's skills folder.

## Use

```
python3 skills/inspect-page/scripts/inspect_page.py http://localhost:8000/
```

```
http://localhost:8000/
  desktop: HTTP 200, loaded in 0.4s, page 1366x3101, 32 requests
  mobile: HTTP 200, loaded in 0.3s, page 390x6705, 33 requests
  2 problems found:
    - page error: TypeError: Cannot read properties of null (reading 'textContent') [mobile]
    - HTTP 404: GET http://localhost:8000/images/team.jpg [desktop, mobile]
  saved in captures/20260105-141502_localhost-8000/
```

Run it with `--help` for all options.

```
python3 skills/compare-pages/scripts/compare_pages.py http://localhost:8000/ https://example.com/
```

```
A: http://localhost:8000/
B: https://example.com/
  desktop: differences found (0.4% of the picture changed)
  changed:
    - a.button "Apply": border-radius 0px → 8px; padding 12px 20px → 16px 20px; 8px taller [desktop]
  moved only:
    - 8px down: 5 elements, first h2 "Hours" [desktop]
```

`compare-pages` uses `inspect-page` to take its captures, so install both.

Captures can contain private page content. `captures/` is ignored by git in this repo; do the same in yours.

## Tests

```
python3 -m pip install -r requirements-dev.txt
python3 -m pytest tests
```

The tests open a real browser on pages served from your own machine. The Camoufox test needs Camoufox installed.
