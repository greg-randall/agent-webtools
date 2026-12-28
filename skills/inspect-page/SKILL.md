---
name: inspect-page
description: Use when a web page needs to be seen or checked in a real browser - after changing HTML, CSS, JavaScript, a template or a theme; when a layout looks wrong, differs between desktop and mobile, or scrolls sideways; when looking for console errors, JavaScript errors, 404s, failed requests or broken images; or when the user asks for screenshots of a page.
---

# Inspect page

Loads pages in a real browser as a desktop window and an emulated phone, takes screenshots, and prints a short list of
problems. The script is `scripts/inspect_page.py` in this skill's folder:

```
python3 <this skill's folder>/scripts/inspect_page.py URL [URL ...] [options]
```

Output goes to a new folder under `captures/` in the current directory (change it with `--out`). Nothing is overwritten.

## Choosing options

| Need | Options |
|---|---|
| See the page and its problems | none |
| Only find errors | `--only checks` |
| Only images | `--only screenshots` |
| One screen size | `--desktop`, `--mobile` or `--size 768x1024` |
| Before and after a change | `--tag before --freeze-animations`, then use the `compare-pages` skill |
| A cookie banner or popup covers the page | `--click "text=Accept"` |
| Blank out a part that keeps changing | `--hide ".countdown"` |
| Menu or button hover states | `--hover "nav a"` (desktop; `--hover wp-nav` for WordPress block menus) |
| Slow page, or why something did not load | `--full`, then read `<size>_network.txt` and `<size>_console.txt` |
| Many pages | `--urls-file pages.txt` |
| Chromium is blocked or hangs | `--browser camoucat` (mobile becomes a narrow window, not a phone) |

`--help` lists the rest.

## Reading the results

1. Read the printed summary. Each problem is listed once, with the sizes it happened at.
2. View `<size>_first-screen.png`, then the `<size>_part_<N>.png` files that cover the area in question.
3. View `<size>_full.png` only when there are no part files: tall images are shrunk when viewed and text becomes
   unreadable.
4. `report.json` has every detail but can be very large. Pull out the fields you need rather than reading all of it.
5. `<size>_elements.json` lists every visible element with its text, position and final styles. Search it to answer
   questions such as which font size a heading ended up with.

"No problems found" covers loading and script errors only. Whether the page looks right has to be judged from the images.
