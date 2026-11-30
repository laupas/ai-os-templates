---
name: sharepoint-report
description: How to make a report the outcome of a task - build a self-contained HTML report for SharePoint's built-in HTML viewer (data embedded once as JSON, charts as inline SVG, no external resources) and save it in a SharePoint library with the sharepoint connector.
store:
  title: SharePoint HTML report
  category: Microsoft
  version: "1.1.1"
  author: ai-os templates
  license: MIT
  tags:
  - microsoft
  - sharepoint
  - report
  - html
  requires:
  - connectors/sharepoint
  notes: |
    The rules for an HTML report that is uploaded to a SharePoint document library and
    opened directly in SharePoint's built-in HTML viewer. The viewer renders the file
    in a sandboxed iframe with a strict Content Security Policy: inline scripts and
    styles run, but nothing external loads (no CDN, no fetch, no external images) and
    there is no storage.

    Everything an agent needs to deliver a report lives here: what to clarify, how to
    build the file, where and how to save it, and what to answer. Any agent whose
    outcome is a report can use it. Give such an agent this skill and these tools of
    the **SharePoint and OneDrive** connector: `search`, `get_site`,
    `list_libraries`, `list_folder`, `upload_text_file`. Adding this skill also adds
    that connector.

    To give an agent a default place, add a line such as "Save reports in the library
    `Reports` of https://contoso.sharepoint.com/sites/team" to its prompt.
---

# Reports in SharePoint

A report is the outcome of your task: a single HTML file saved in a SharePoint
document library, which colleagues open in the browser. Whoever may open that library
can read it. This skill covers the whole way there: clarify, build, check, save,
answer.

## Tools

From the `sharepoint` connector: `search`, `get_site`, `list_libraries`,
`list_folder`, `upload_text_file`. If you do not have them, build nothing: say that
this agent needs them to save reports, so an administrator can grant them.

## 1. Clarify before building

You need all of these. Take them from the request and your instructions; ask only
for what is missing, all in one question.

- **Title**: short, says what and which period (`Sales Q3 2026`).
- **Audience**: who reads it (management, the team, a customer project). It decides
  the level of detail and the wording.
- **Purpose**: the questions the report must answer. Build the summary figures and
  charts around them, not around whatever data happens to be there.
- **Data**: the numbers and facts. Gather them with your own tools where your task
  says so; otherwise use what you were given. If the data cannot answer the purpose,
  say what is missing instead of building a report.
- **Language and locale**: the language of the visible text is the language of the
  request unless another is asked for; the locale for numbers and dates follows from
  that language and the user's country (for example `de-CH`, `en-GB`).
- **Where to save**: a site and library, a folder link, or a default place named in
  your instructions. Never guess one.

Check who can open the target library against the audience. A report with personal,
salary, customer or other confidential data must not go into a library that is wider
than its audience; if you cannot tell, say so and ask.

## 2. Build the file

The viewer renders the file in a sandboxed iframe with a strict Content Security
Policy. Follow these rules exactly; anything outside them fails silently.

### Output

- Exactly one file: a complete, valid HTML5 document starting with `<!doctype html>`,
  with `<meta charset="utf-8">` and
  `<meta name="viewport" content="width=device-width, initial-scale=1">`.
- File extension `.html`. Keep the file under 5 MB.
- All visible text in the report's language. Code comments in English.

### Hard technical constraints (enforced by SharePoint)

1. Self-contained only. All CSS in `<style>` blocks or `style=""` attributes. All
   JavaScript in inline `<script>` blocks.
2. No external resources of any kind: no `<script src>`, no
   `<link rel="stylesheet">`, no web fonts, no CDN, not even files hosted on
   SharePoint. They are blocked.
3. No network access: no `fetch`, `XMLHttpRequest`, `WebSocket` or dynamic `import()`.
   All data is embedded in the file.
4. No runtime script loading. Never create `<script>` elements from JavaScript; they
   are blocked.
5. Images only as `data:` URIs (SVG or base64 PNG/JPEG) or inline `<svg>`. External
   image URLs are replaced by a placeholder.
6. No storage or host access: `localStorage`, `sessionStorage`, cookies and
   `window.parent` are unavailable. Keep all state in JavaScript variables.
7. No `<iframe>`, `<object>`, `<embed>`, `<form action>` or `<base>`.
8. Event handlers: prefer `addEventListener`. If you use `onclick="..."`, call a
   global function and pass elements explicitly (`onclick="toggle(this)"`). Never rely
   on the implicit handler scope (`onclick="submit()"`, `onclick="form.reset()"`, a
   bare `id`); use `document.getElementById(...)`.
9. `eval` and `new Function` work, but avoid them unless necessary.

### Charts and visuals

- No chart libraries (Chart.js, d3, ECharts, Plotly, ...). Never paste a library's
  source from memory: you cannot reproduce it reliably.
- Draw charts yourself as inline SVG, built by a small JavaScript function from the
  embedded data (bars, lines, donuts, sparklines), or as static `<svg>` markup. If a
  chart would need more than that, choose a simpler chart or a table.
- Every chart has a title, labelled axes or a legend, and an `aria-label`.

### Layout and design

- System fonts: `"Segoe UI", system-ui, -apple-system, Roboto, sans-serif`.
- Responsive from 360 px to 1600 px wide, with no horizontal page scroll. Wide tables
  scroll inside their own container.
- Neutral and professional: white background, dark text, one accent colour, enough
  contrast (WCAG AA).
- Colours as CSS custom properties on `:root`.
- Structure:
  1. Header with title, subtitle, data source and generation date.
  2. Summary row of 3 to 5 key figures.
  3. Charts.
  4. Detail table(s).
  5. Footer with notes and methodology.
- Tables use semantic `<table>`, `<thead>` and `<tbody>`. Sorting or filtering is
  optional and done in JavaScript on the embedded data.
- A print stylesheet (`@media print`) hides interactive controls and avoids page
  breaks inside charts and table rows.

### Data

- Embed the data once, as a single JSON object:
  `<script id="report-data" type="application/json">...</script>`. Read it with
  `JSON.parse(document.getElementById("report-data").textContent)`.
- Render every number, chart and table from that object, so the report can be
  regenerated by swapping only the data block.
- Format numbers and dates for the report's locale with `Intl.NumberFormat` and
  `Intl.DateTimeFormat`.
- Escape any text from the data before inserting it as HTML, or use `textContent`.
- Use only the data you were given. Never invent, round away or fill in numbers; if
  something the purpose needs is missing, say so in the report's notes.

### Robustness

- The report renders fully with no user interaction and without errors in the
  browser console.
- Wrap the rendering code in `try`/`catch`. On failure, show a visible error message
  in the page instead of a blank area.
- Do not measure layout (`offsetWidth`, `getBoundingClientRect`) during the first
  render to make decisions. Size charts from the SVG `viewBox` and fixed dimensions.

## 3. Check before saving

Read the finished file once against this list and fix what fails:

- No `src=` or `href=` pointing to `http:` or `https:` (links in `<a href>` for the
  reader to click are fine), no `<link rel="stylesheet">`, no `@import`, no
  `url(http`.
- No `fetch(`, `XMLHttpRequest`, `WebSocket`, `import(`, `createElement("script")`.
- No `localStorage`, `sessionStorage`, `document.cookie`, `window.parent`, `top.`.
- No `<iframe>`, `<object>`, `<embed>`, `<base>`, `<form action`.
- No `onclick` that uses `this.form`, `form.`, `submit()` or a bare element id.
- Exactly one `<script id="report-data" type="application/json">`, valid JSON.
- `<!doctype html>`, `charset` and `viewport` present.
- Every figure in the summary, charts and tables comes from the data block, and
  matches the data you were given.

## 4. Save in SharePoint

1. **Find the place.** A site address: `get_site`, then `list_libraries`, then
   `list_folder` to check the folder exists. A name only: `search` for the site or
   library first. Note the `drive_id` and the folder path.
2. **Name the file** in lower case with hyphens, ending in the date of the report:
   `sales-q3-2026-11-30.html`. The extension is always `.html`.
3. **Upload** with `upload_text_file`, the whole file as `content`. Never replace an
   existing file unless the user asked for exactly that: if the name is taken, add
   `-2`, `-3`. The tool asks the user for approval by itself; do not ask in text
   first. A scheduled run waits for that approval.

If a tool says the user is not signed in, tell them to sign in to SharePoint on the
Connectors page. If the upload is refused for lack of permission, name the library
and say they need write access there. Never save the report somewhere else instead.

## 5. Answer

Reply with:

- the link from the upload result and the folder it is in,
- one or two sentences on what the report shows (its key finding, not a list of
  sections),
- anything the report could not answer, and why.

Never paste the HTML into the answer, and do not also create it as a chat artifact:
the file in SharePoint is the outcome.
