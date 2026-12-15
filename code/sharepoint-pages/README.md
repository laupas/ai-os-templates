# sharepoint-pages: SharePoint site pages with any web part

A code connector for SharePoint **site pages** with any web part, iframes (the
Embed web part) included. It calls SharePoint's own REST API
(`_api/sitepages/pages`) the way PnP does, because
[Microsoft Graph's pages API](https://learn.microsoft.com/en-us/graph/api/sitepage-create)
creates only a fixed list of web parts and no Embed. The `sharepoint` connector
keeps its Graph page tools for everything else; this one is for pages with embeds or
web parts Graph cannot make.

Its token is for SharePoint (`https://<tenant>.sharepoint.com/AllSites.Write`), not
for Graph, hence a connector of its own. Every user signs in with their own work
account and edits only the sites they may edit. The server sends the token to
`SHAREPOINT_HOST` and nowhere else: a site on another host is refused. It stores
nothing.

| file | what |
|---|---|
| `connector.yaml` | the manifest: `SHAREPOINT_HOST`, approvals for every write, settings |
| `server.py` | the MCP server: 2 tools that read, 3 that write |
| `tests/` | its tests, against a fake SharePoint |

## Tools

Reading: `list_pages` (the Site Pages library, newest change first), `read_page`
(text, with embeds and web parts named; `raw` gives every control of
`CanvasContent1`).

Writing, each approved by a human first: `create_page` (a draft), `update_page`
(title, or the whole content), `publish_page`.

A page is built from sections: HTML text, a block, or `{"layout", "emphasis",
"columns": [[block, …], …]}` with the layouts `oneColumn`, `twoColumns`,
`threeColumns`, `oneThirdLeftColumn`, `oneThirdRightColumn` and `fullWidth`, and the
emphasis `none`, `neutral`, `soft` or `strong`. A block is:

- `{"html": …}`: a text web part, simple HTML only (refused otherwise, since
  SharePoint would drop it unseen).
- `{"embed": "https://…" | "<iframe …>", "height": 600}`: the Embed web part. An
  address becomes an iframe of it.
- `{"web_part": name or id, "properties", "server_processed_content",
  "data_version", "title"}`: any other web part. Microsoft documents the ids but not
  the properties; `read_page(raw=true)` of a page that has one shows them to copy.

Writing follows PnP: `POST sitepages/pages` (an empty article page), `checkoutpage`
if needed, `savepage` with `CanvasContent1` (the controls, as a JSON string) and
`LayoutWebpartsContent` (a plain title area), and `publish`.

## Not verified against a tenant yet

The REST calls and the control format follow PnPjs and PnP Core. The Embed web
part's properties (`embedCode`, `cachedEmbedCode`, `shouldScaleWidth`, data version
1.2) are not documented by Microsoft: if an embed comes out empty although its
domain is allowed, build one by hand, compare with `read_page(raw=true)`, and adjust
`_control` in `server.py`.

## Embeds need an allowed domain

SharePoint shows an iframe only if its domain is in the site's **Site settings,
HTML Field Security** list. Common ones such as YouTube, Vimeo and Microsoft
Stream are usually on it; a site owner adds others (check your own SharePoint's
domain there too).

## The connector

```yaml
config:
  code: sharepoint-pages
  oauth:
    authorization_endpoint: https://login.microsoftonline.com/${M365_TENANT_ID}/oauth2/v2.0/authorize
    token_endpoint: https://login.microsoftonline.com/${M365_TENANT_ID}/oauth2/v2.0/token
    client_id: ${M365_CLIENT_ID}
    client_secret: ${M365_CLIENT_SECRET}
    scopes: [https://${SHAREPOINT_HOST}/AllSites.Write, offline_access]
sign_in: per_user
```

`AllSites.Write` is a **SharePoint** delegated permission (API permissions, add a
permission, SharePoint), not a Graph one. Needs ai-os with sign-in for code
connectors (`AIOS_ACCESS_TOKEN`). With ai-os 2.35.0 or later it reads the token
again before every call (`AIOS_ACCESS_TOKEN_FILE`), so a turn that runs longer than
the token (a long workflow, an approval that waits) keeps working; with an older
ai-os such a turn fails with "sign in again".
