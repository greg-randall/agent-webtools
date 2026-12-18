---
name: check-accessibility
description: Use when checking a web page or site for accessibility problems - WCAG or ADA compliance, screen reader or keyboard use, color contrast, text over photos, focus outlines, menus, form errors, alt text, headings, zoom and small screens; after changing a template, theme, menu, form or colors; or when the user mentions axe, WAVE, a11y or an accessibility complaint.
---

# Check accessibility

Tests pages in a real browser against WCAG 2.1 A and AA, and prints a numbered list of problems. The script is
`scripts/check_accessibility.py` in this skill's folder. It needs the `inspect-page` skill beside it.

```
python3 <this skill's folder>/scripts/check_accessibility.py URL [URL ...] [options]
```

A page takes about a minute. Output goes to a new folder under `captures/` (change it with `--out`).

## Choosing options

| Need | Options |
|---|---|
| Everything | none |
| A cookie banner covers the page | `--click "text=Accept"` |
| Only the page's own content, not the header and footer | `--within main` |
| Only one kind of check, e.g. after a fix | `--only rules`, `keyboard`, `menus`, `reflow` or `motion` |
| A form's error messages | `--submit-form "#signup"` (submits it empty; nothing reaches the site) |
| WAVE results too | `--wave`, when the user asks for WAVE (downloads the extension the first time) |
| Many pages | `--urls-file pages.txt`; problems shared by several pages are listed once |
| Every element, not the first 5 per problem | `--all` |

## Reading the results

| Group | Meaning |
|---|---|
| problems | Fails WCAG 2.1 A or AA |
| needs a person to look | The tool cannot decide. Look at the element or the screenshot before calling it a problem |
| WAVE errors / alerts | What WAVE reports. Often the same things axe found. Alerts are frequently harmless |
| advice | Good practice; not required by AA |

1. Read the printed list. Numbers match the outlines in `<size>_marked_<N>.png`; view those to see where things are.
2. Read the `note:` lines. They say what was not checked.
3. `<size>_tab-order.txt` lists every keyboard stop in order. Check that the order makes sense.
4. `report.json` has the HTML of each element. Search it rather than reading all of it.

After a fix, run the same command again.

Automated checks find only part of what can be wrong. "No problems found" does not mean the page is accessible or
compliant, so do not tell the user that it is. Whether alt text is accurate, for example, needs a person.
