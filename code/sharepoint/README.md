# sharepoint: SharePoint and OneDrive through Microsoft Graph

A code connector for the SharePoint sites, document libraries and lists, and the
OneDrive, of a Microsoft 365 account. It calls
[Microsoft Graph](https://learn.microsoft.com/en-us/graph/api/resources/sharepoint)
directly: no Copilot license, no container of its own.

Every user signs in with their own work account on the Connectors page, and a turn
hands the server only that user's access token (`AIOS_ACCESS_TOKEN`), so an agent
sees exactly what the user may see. The server stores nothing.

| file | what |
|---|---|
| `connector.yaml` | the manifest: approvals for every write, settings (`read_only`, limits) |
| `server.py` | the MCP server: 9 tools that read, 8 that write |
| `tests/` | its tests, against a fake Graph |

## Tools

Reading: `search` (files by name and content, sites, list items; Microsoft Search
syntax), `get_site`, `list_libraries`, `list_folder`, `read_file`, `list_lists`,
`list_list_items`, `list_pages`, `read_page` (a page's text, section by section).

Graph hands out folders and lists in pages. `list_folder` and `list_list_items` follow
the pages (`@odata.nextLink`, only to the Graph address: the token goes nowhere else)
up to `max_listed` items (1000, locked), and answer `{"items": [...], "complete": …}`;
when `complete` is false, a `note` says so. `search` takes at most `max_results` (25,
locked) per call and answers `results`, `total` and, when more are left,
`next_offset` to pass as `offset`.

Writing, each approved by a human first: `upload_text_file`, `move_item` (within one
library), `rename_item`, `create_list_item`, `update_list_item`, `create_page`,
`update_page`, `publish_page`. None of them replaces
an existing item unless asked to (only `upload_text_file` can be). With the setting `read_only` (locked: only an administrator
changes it) none of these is offered.

`read_file` reads as text:

- PDF, page by page, with [pypdf](https://pypi.org/project/pypdf/), which ai-os brings
  along. A page without text (a scan) is drawn as a grayscale picture with
  [pypdfium2](https://pypi.org/project/pypdfium2/) and goes to the model, which reads
  it: that is the OCR, with nothing installed beside it. At most `max_scanned_pages`
  (10) per file; the agent is told which pages it got as pictures and which not.
- Word, Excel (every sheet, tab-separated) and PowerPoint (every slide), also with
  macros (`.docm`, `.xlsm`, `.pptm`), with Python's standard library.
- The old `.doc`, `.xls`, `.ppt`, OpenDocument, RTF and mails (`.msg`, `.eml`): Microsoft
  turns them into a PDF first (`/content?format=pdf`).
- Text files (`.txt`, `.md`, `.csv`, `.json`, code, subtitles, …).

A picture (PNG, JPEG, GIF, WebP, up to 5 MB) goes to the agent as the picture itself,
so the model sees it. Other kinds give only their details and link. Files above
`max_file_mb` are not downloaded. PDFs need an ai-os from 2026-11-26 or later,
scanned pages one that brings pypdfium2 along; an older one says it cannot show them.

## Site pages

`create_page` makes a modern page in the site's Site Pages through Graph's pages API,
as a draft only its author sees; `publish_page` makes it visible. `update_page`
changes the title or replaces the whole content (again a draft until published).

A page is a list of sections: HTML text (a full-width text block), one block, or
`{"layout", "emphasis", "columns": [[block, …], …]}` with the layouts `oneColumn`,
`twoColumns`, `threeColumns`, `oneThirdLeftColumn`, `oneThirdRightColumn`,
`fullWidth` and the emphasis `none`, `neutral`, `soft`, `strong`. A block is
`{"html": …}` or `{"web_part": name or id, "properties", "server_processed_content",
"data_version", "title"}`, with the names of the web parts Graph documents: image,
image_gallery, button, call_to_action, quick_links, link_preview, document_embed,
youtube, bing_maps, people, org_chart, divider, spacer. Microsoft documents their
ids but not their properties: `read_page(raw=true)` shows a page's layout as Graph
holds it, to copy a web part from.

A text block keeps only simple HTML (h2 to h4, paragraphs, lists, tables, links,
bold and italic, quotes, code); the server refuses anything else, such as script,
style, svg, img or a `style` attribute, instead of letting SharePoint drop it
unseen. Graph cannot make the Embed web part (iframes): the `sharepoint-pages`
connector does, through SharePoint's REST API. An HTML report with charts belongs in
a library as a file (`upload_text_file`), or embedded with `sharepoint-pages`. No
extra permission: `Sites.ReadWrite.All` covers pages.

## The connector

```yaml
config:
  code: sharepoint
  oauth:
    authorization_endpoint: https://login.microsoftonline.com/${M365_TENANT_ID}/oauth2/v2.0/authorize
    token_endpoint: https://login.microsoftonline.com/${M365_TENANT_ID}/oauth2/v2.0/token
    client_id: ${M365_CLIENT_ID}
    client_secret: ${M365_CLIENT_SECRET}
    scopes: [User.Read, Sites.ReadWrite.All, Files.ReadWrite.All, offline_access]
sign_in: per_user
```

For read only, `Sites.Read.All` and `Files.Read.All` are enough. These are delegated
permissions: the `.All` means every site *the user* can open, not the whole tenant.

Needs ai-os with sign-in for code connectors (`AIOS_ACCESS_TOKEN`). With ai-os
2.35.0 or later it reads the token again before every call
(`AIOS_ACCESS_TOKEN_FILE`), so a turn that runs longer than the token (a long
workflow, an approval that waits) keeps working; with an older ai-os such a turn
fails with "sign in again".
