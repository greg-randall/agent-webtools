---
name: compare-pages
description: Use when checking whether a change to a web page altered anything it should not have, or how two versions of a page differ - before and after a CSS, template, theme, plugin or content change; dev or staging against production; visual regression checks after an upgrade; or when the user asks what is different between two pages.
---

# Compare pages

Compares two versions of a page in a real browser and lists what changed, separately from what only moved. The script
is `scripts/compare_pages.py` in this skill's folder. It needs the `inspect-page` skill beside it.

```
python3 <this skill's folder>/scripts/compare_pages.py A B [options]
```

A and B can each be a URL, a local HTML file, or a capture folder made by `inspect-page`.

## Before and after a change

Capture **before editing anything**; the old version cannot be captured later.

1. `python3 <inspect-page folder>/scripts/inspect_page.py URL --tag before --freeze-animations`
2. Make the change.
3. `python3 <this skill's folder>/scripts/compare_pages.py <folder printed in step 1> URL`

Use the same `--click` and `--hide` options in steps 1 and 3.

## Dev against production

`compare_pages.py http://localhost:8000/about https://example.com/about`

For many pages, give the two site addresses and a list of paths. Pages are ranked by how much changed:
`compare_pages.py http://localhost:8000 https://example.com --paths-file paths.txt`

When one site shows both versions, such as a preview at `?preview=1`, put the parameter on the second address and
ignore it: `compare_pages.py https://example.com "https://example.com/?preview=1" --paths-file paths.txt
--ignore-param preview`. This also works with two folders of captures.

## Options

| Need | Options |
|---|---|
| Countdown, carousel or date that always differs | `--hide ".countdown"` |
| A cookie banner covers the page | `--click "text=Accept"` |
| Addresses differ only by a parameter | `--ignore-param preview` |
| One screen size | `--desktop`, `--mobile` or `--size 768x1024` |
| Every line, not the first 15 per section | `--all` |

## Reading the results

| Section | Meaning |
|---|---|
| changed | An element's text, link, image, size or final style differs |
| only in A / only in B | Removed / added |
| looks different, cause not found | The pictures differ but no listed change accounts for it. Look at the image |
| new problems in B | Errors that A did not have |
| moved only | Shifted because of something else on the page. Rarely a problem by itself |

`FAILED: A and B both ended up at …` means a redirect sent both addresses to one page, so nothing was compared.

1. Read the printed lists and compare them with the change that was intended. Anything else listed is a side effect.
2. View the `<size>_change_<N>.png` files to see the changed areas, outlined in magenta. Skip
   `<size>_side-by-side.png` on tall pages: it is shrunk when viewed and becomes unreadable.
3. Differences that make no sense, or that differ between runs, are usually content that changes on its own. Compare
   the page with itself to find it, then `--hide` it.
