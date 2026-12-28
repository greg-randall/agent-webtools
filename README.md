# agent-webtools

Web development tools for coding agents, and for people. Each tool is an ordinary command-line script with a short
`SKILL.md` that tells an agent when and how to use it.

| Tool | What it does |
|---|---|
| [`inspect-page`](skills/inspect-page/) | Opens pages at desktop and phone sizes, takes screenshots, and lists problems: JavaScript and console errors, failed requests, broken images, videos and fonts, and sideways scrolling |
| [`compare-pages`](skills/compare-pages/) | Compares two versions of a page, such as before and after a change or dev and production. Lists what changed, separately from what only moved, with the changed areas outlined |
| [`check-accessibility`](skills/check-accessibility/) | Checks pages against WCAG 2.1 AA: axe-core's rules, contrast of text over photos, keyboard focus, menus, small screens and zoom, reduced motion, and form errors. Can also run the WAVE extension |

## Install

Needs Python 3.11 or newer.

```
python3 -m pip install -r requirements.txt
python3 -m playwright install chromium
```

Optional: `inspect-page` and `compare-pages` can use Camoucat, a Firefox-based browser, with `--browser camoucat`,
for sites that block Chromium or keep it waiting. To add it: `python3 -m pip install camoucat`, then
`camoucat fetch` (downloads about 1.3 GB).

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

```
python3 skills/check-accessibility/scripts/check_accessibility.py http://localhost:8000/
```

```
http://localhost:8000/
  54 tab stops (desktop); 5 menus tried (desktop)
  problems (fail WCAG 2.1 A or AA):
    1. Images must have alternative text (image-alt, WCAG 1.1.1) [desktop, mobile]
         img.team
    2. Nothing shows that this has keyboard focus (focus-visible, WCAG 2.4.7) [desktop]
         a.button "Apply"
```

`compare-pages` and `check-accessibility` use `inspect-page` to load pages, so install it with them.

`--wave` downloads the WAVE extension from the Chrome Web Store to `~/.cache/agent-webtools/wave` the first time. WAVE
belongs to WebAIM and is not part of this repo.

Captures can contain private page content. `captures/` is ignored by git in this repo; do the same in yours.

## Tests

```
python3 -m pip install -r requirements-dev.txt
python3 -m pytest tests
```

The tests open a real browser on pages served from your own machine. The Camoucat test needs Camoucat installed, and
the WAVE test downloads WAVE the first time.

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md). You may use, change and share these tools for any noncommercial purpose,
including personal projects, research, schools, universities, charities and government. Selling them, or using them
for a business, needs permission from the copyright holder.
