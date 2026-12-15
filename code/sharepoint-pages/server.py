"""SharePoint pages: modern site pages with any web part, iframes (Embed) included,
through SharePoint's own REST API (`_api/sitepages/pages`), as the signed-in user.

Microsoft Graph creates pages only with a fixed list of web parts and no Embed, so
this connector speaks to SharePoint itself, the way PnP does: create the page, save
its canvas (`CanvasContent1`), publish. Its token is for SharePoint
(`https://<tenant>.sharepoint.com`), not for Graph, which is why it is a connector of
its own. ai-os hands it the turn's token as AIOS_ACCESS_TOKEN; it is sent to
SHAREPOINT_HOST and nowhere else. The server keeps nothing.
"""

import json
import os
import re
import sys
import uuid
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

DEFAULTS = {"read_only": False, "max_listed": 500, "max_text_chars": 40000}
SETTINGS = DEFAULTS | json.loads(os.environ.get("AIOS_CONNECTOR_SETTINGS") or "{}")
HOST = (os.environ.get("SHAREPOINT_HOST") or "").strip().lower().removeprefix("https://")
HOST = HOST.strip("/")
# Only the tests set this: where SHAREPOINT_HOST's REST calls go instead.
BASE = os.environ.get("SHAREPOINT_PAGES_BASE_URL")
TIMEOUT = aiohttp.ClientTimeout(total=60)
GUID = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")

PAGE_TAGS = {
    "h2", "h3", "h4", "p", "br", "hr", "strong", "b", "em", "i", "u", "s", "strike", "sup",
    "sub", "a", "ul", "ol", "li", "blockquote", "pre", "code", "table", "thead", "tbody",
    "tfoot", "tr", "th", "td", "caption", "span", "div",
}  # fmt: skip
"""What SharePoint's text web part keeps. It drops anything else without a word."""
PAGE_ATTRIBUTES = {"href", "title", "colspan", "rowspan"}

LAYOUTS = {
    "oneColumn": [12],
    "twoColumns": [6, 6],
    "threeColumns": [4, 4, 4],
    "oneThirdLeftColumn": [4, 8],
    "oneThirdRightColumn": [8, 4],
    "fullWidth": [0],
}
"""A section's layouts and the factor of each column (12 is the whole width; 0 is a
full-width section, PnP's `OneColumnFullWidth`)."""
EMPHASES = {"none": 0, "neutral": 1, "soft": 2, "strong": 3}
EMBED = "490d7c76-1824-45b2-9de3-676421c997fa"
"""The Embed web part (PnP's ContentEmbed): embed code or an iframe."""
WEB_PARTS = {
    "embed": EMBED,
    "image": "d1d91016-032f-456d-98a4-721247c305e8",
    "image_gallery": "af8be689-990e-492a-81f7-ba3e4cd3ed9c",
    "button": "0f087d7f-520e-42b7-89c0-496aaf979d58",
    "call_to_action": "df8e44e7-edd5-46d5-90da-aca1539313b8",
    "quick_links": "c70391ea-0b10-4ee9-b2b4-006d3fcad0cd",
    "link_preview": "6410b3b6-d440-4663-8744-378976dc041e",
    "document_embed": "b7dd04e1-19ce-4b24-9132-b60a1c2b910d",
    "youtube": "544dd15b-cf3c-441b-96da-004d5a8cea1d",
    "bing_maps": "e377ea37-9047-43b9-8cdb-a761be2f8e09",
    "people": "7f718435-ee4d-431c-bdbf-9c4ff326f46e",
    "org_chart": "e84a8ca2-f63c-4fb9-bc0b-d8eef5ccb22b",
    "divider": "2161a1c6-db61-4731-b97c-3cdb303f7cbb",
    "spacer": "8654b779-4886-46d4-8ffb-b5ed960ee986",
}
TITLE_AREA = "cbe7b0a9-3504-44dd-a3a3-0e5cacd07788"
EMPTY_CONTENT = {"htmlStrings": {}, "searchablePlainTexts": {}, "imageSources": {}, "links": {}}


class PagesError(ToolError):
    """What SharePoint refused, in words an agent can pass on."""


class SharePointRest:
    """Calls SharePoint's REST API as the signed-in user, on SHAREPOINT_HOST only."""

    def __init__(
        self,
        token: str | None,
        host: str = HOST,
        base: str | None = BASE,
        token_file: str | None = None,
    ) -> None:
        self._started_with = token
        self._token_file = token_file
        self._host = host
        self._base = base.rstrip("/") if base else None

    @property
    def _token(self) -> str | None:
        """The sign-in's token as it is now: ai-os rewrites the file with every
        renewal, so a long turn keeps working. Read before every request; the token
        the turn started with only where there is no file."""
        if self._token_file:
            try:
                return Path(self._token_file).read_text(encoding="utf-8").strip() or None
            except OSError:
                pass
        return self._started_with

    def site(self, site_url: str) -> str:
        """The site's address, checked to be on SHAREPOINT_HOST: the token goes
        nowhere else."""
        if not self._host:
            raise PagesError("SHAREPOINT_HOST is not set: set it on the connector")
        parts = urlsplit(site_url.strip())
        if parts.scheme != "https" or (parts.hostname or "").lower() != self._host:
            raise PagesError(
                f"the site must be on https://{self._host}/ (this connector's tenant), "
                f"not {site_url}"
            )
        path = re.sub(r"/(SitePages|Pages|Shared%20Documents|Forms)(/.*)?$", "", parts.path)
        return f"https://{self._host}{path.rstrip('/')}"

    async def call(
        self, method: str, site: str, path: str, body: Any = None, match: bool = False
    ) -> dict[str, Any]:
        if not self._token:
            raise PagesError("not signed in to SharePoint: sign in on the Connectors page")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json;odata=nometadata",
            "Content-Type": "application/json;charset=utf-8",
        }
        if match:
            headers["IF-MATCH"] = "*"
        url = site + "/_api/" + path
        if self._base:  # the tests' fake SharePoint
            url = self._base + url.removeprefix(f"https://{self._host}")
        async with (
            aiohttp.ClientSession(timeout=TIMEOUT) as session,
            session.request(
                method, url, json=body, headers=headers, allow_redirects=False
            ) as response,
        ):
            return self._answer(response.status, await response.read())

    @staticmethod
    def _answer(status: int, raw: bytes) -> dict[str, Any]:
        try:
            data = json.loads(raw) if raw.strip() else {}
        except ValueError:
            data = {}
        if status == 401:
            raise PagesError("SharePoint refused the sign-in (401): sign in again")
        if status >= 300:
            error = (data.get("odata.error") or data.get("error") or {}) if data else {}
            message = error.get("message")
            if isinstance(message, dict):
                message = message.get("value")
            message = message or raw.decode(errors="replace")[:300]
            if status == 403:
                message += " (403: the signed-in user may not edit pages on this site)"
            raise PagesError(f"SharePoint answered {status}: {message}")
        return data if isinstance(data, dict) else {"value": data}


class _PageHtml(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: set[str] = set()
        self.attributes: set[str] = set()
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.add(tag)
        self.attributes.update(name for name, _ in attrs)
        if tag in ("p", "br", "li", "tr", "h2", "h3", "h4", "div", "blockquote", "hr"):
            self.text.append("\n")
        elif tag in ("td", "th"):
            self.text.append("\t")

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def check_page_html(fragment: str) -> None:
    """Refuses HTML the text web part would strip, so nothing is lost unseen."""
    parser = _PageHtml()
    parser.feed(fragment)
    wrong = sorted(parser.tags - PAGE_TAGS)
    if wrong:
        raise PagesError(
            "a text block keeps only simple HTML: "
            + ", ".join(f"<{t}>" for t in wrong)
            + " would be dropped. Use h2 to h4, p, lists, tables, links, strong, em, "
            'blockquote, pre and code. An iframe is an {"embed": …} block.'
        )
    extra = sorted(parser.attributes - PAGE_ATTRIBUTES)
    if extra:
        raise PagesError(
            "a text block drops these attributes: " + ", ".join(extra) + " (only href, "
            "title, colspan and rowspan)"
        )


def page_text(html: str) -> str:
    parser = _PageHtml()
    parser.feed(html)
    return re.sub(r"\n\s*\n+", "\n\n", "".join(parser.text)).strip()


def embed_code(value: str, height: int | None = None) -> str:
    """Embed code from an address (an iframe of it) or from embed code as given."""
    value = value.strip()
    if value.lower().startswith("https://"):
        tall = max(100, min(int(height or 600), 4000))
        source = value.replace('"', "%22")
        return (
            f'<iframe src="{source}" width="100%" height="{tall}" frameborder="0" '
            "allowfullscreen></iframe>"
        )
    if "<iframe" not in value.lower():
        raise PagesError("an embed is an https:// address or embed code with an <iframe>")
    if "<script" in value.lower():
        raise PagesError("embed code with <script> is not taken: give the iframe only")
    return value


def _emphasis(level: int) -> dict[str, int]:
    return {"zoneEmphasis": level} if level else {}


def _web_part_data(block: dict[str, Any], type_id: str, instance: str) -> dict[str, Any]:
    content = {**EMPTY_CONTENT, **(block.get("server_processed_content") or {})}
    return {
        "id": type_id,
        "instanceId": instance,
        "title": block.get("title") or "",
        "description": block.get("description") or "",
        "dataVersion": str(block.get("data_version") or "1.0"),
        "properties": block.get("properties") or {},
        "serverProcessedContent": content,
    }


def _control(block: Any, position: dict[str, int], emphasis: dict[str, int]) -> dict[str, Any]:
    """One block as a CanvasContent1 control."""
    if isinstance(block, str):
        block = {"html": block}
    if not isinstance(block, dict):
        raise PagesError('a block is HTML text, {"html": …}, {"embed": …} or {"web_part": …}')
    instance = str(uuid.uuid4())
    base = {"id": instance, "position": position, "emphasis": emphasis, "displayMode": 2}
    if "html" in block:
        html = str(block["html"])
        check_page_html(html)
        return {
            **base,
            "controlType": 4,
            "anchorComponentId": instance,
            "editorType": "CKEditor",
            "addedFromPersistedData": False,
            "innerHTML": html,
        }
    if "embed" in block:
        code = embed_code(str(block["embed"]), block.get("height"))
        part = {
            "title": block.get("title") or "Embed",
            "data_version": "1.2",
            "properties": {
                "embedCode": code,
                "cachedEmbedCode": code,
                "shouldScaleWidth": True,
                "tempState": {},
            },
        }
        type_id = EMBED
    elif "web_part" in block:
        kind = str(block["web_part"]).strip()
        type_id = WEB_PARTS.get(kind.lower().replace(" ", "_").replace("-", "_"))
        if type_id is None and GUID.match(kind):
            type_id = kind.lower()
        if type_id is None:
            raise PagesError(
                f"unknown web part {kind!r}: one of {', '.join(sorted(WEB_PARTS))}, or the "
                "webPartId read_page(raw=true) shows"
            )
        part = block
    else:
        raise PagesError('a block is HTML text, {"html": …}, {"embed": …} or {"web_part": …}')
    return {
        **base,
        "controlType": 3,
        "webPartId": type_id,
        "reservedHeight": int(block.get("height") or 500),
        "reservedWidth": 500,
        "addedFromPersistedData": False,
        "webPartData": _web_part_data(part, type_id, instance),
    }


def canvas_content(sections: list[Any]) -> list[dict[str, Any]]:
    """The page body as CanvasContent1's controls. A section is HTML text, a single
    block, or {"layout", "emphasis", "columns": [[block, …], …]}."""
    controls: list[dict[str, Any]] = []
    zone = 0
    for section in sections:
        if isinstance(section, str) and not section.strip():
            continue
        if isinstance(section, str) or (isinstance(section, dict) and "columns" not in section):
            section = {"columns": [[section]]}
        if not isinstance(section, dict):
            raise PagesError('a section is HTML text, a block, or {"columns": [[…]]}')
        layout = section.get("layout") or "oneColumn"
        factors = LAYOUTS.get(layout)
        if factors is None:
            raise PagesError(f"layout {layout!r}: one of {', '.join(LAYOUTS)}")
        level = EMPHASES.get(section.get("emphasis") or "none")
        if level is None:
            raise PagesError(f"emphasis {section.get('emphasis')!r}: one of {', '.join(EMPHASES)}")
        columns = section.get("columns") or []
        if len(columns) != len(factors):
            raise PagesError(f"layout {layout} has {len(factors)} columns, not {len(columns)}")
        zone += 1
        for index, (factor, column) in enumerate(zip(factors, columns), start=1):
            blocks = column or []
            if not blocks:
                controls.append(
                    {
                        "displayMode": 2,
                        "emphasis": _emphasis(level),
                        "position": {
                            "zoneIndex": zone,
                            "sectionIndex": index,
                            "sectionFactor": factor,
                            "layoutIndex": 1,
                        },
                    }
                )
            for order, block in enumerate(blocks, start=1):
                position = {
                    "zoneIndex": zone,
                    "sectionIndex": index,
                    "controlIndex": order,
                    "sectionFactor": factor,
                    "layoutIndex": 1,
                }
                controls.append(_control(block, position, _emphasis(level)))
    if not any("controlType" in c for c in controls):
        raise PagesError("a page needs at least one section with content")
    controls.append(
        {
            "controlType": 0,
            "pageSettingsSlice": {"isDefaultDescription": True, "isDefaultThumbnail": True},
        }
    )
    return controls


def title_area(title: str) -> list[dict[str, Any]]:
    """LayoutWebpartsContent: the page's title area, plain."""
    return [
        {
            "id": TITLE_AREA,
            "instanceId": TITLE_AREA,
            "title": "Title area",
            "description": "Title Region Description",
            "dataVersion": "1.4",
            "reservedHeight": 280,
            "serverProcessedContent": EMPTY_CONTENT,
            "properties": {
                "title": title,
                "layoutType": "NoImage",
                "textAlignment": "Left",
                "showTopicHeader": False,
                "showPublishDate": False,
                "topicHeader": "",
                "authorByline": [],
                "authors": [],
                "enableGradientEffect": True,
            },
        }
    ]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _cut(text: str) -> str:
    limit = int(SETTINGS["max_text_chars"])
    return text if len(text) <= limit else text[:limit] + f"\n[cut off at {limit} characters]"


def _page_id(page_id: int | str) -> int:
    try:
        return int(page_id)
    except (TypeError, ValueError):
        raise PagesError("page_id is the page's number, as list_pages shows it") from None


def _row(page: dict) -> dict:
    state = page.get("PromotedState")
    return {
        "page_id": page.get("Id"),
        "title": page.get("Title"),
        "file": page.get("FileName"),
        "news": state == 2 if state is not None else None,
        "modified": (page.get("Modified") or "")[:16] or None,
        "version": page.get("Version"),
        "link": page.get("AbsoluteUrl"),
    }


class Pages:
    """The tools. Each runs with the signed-in user's own SharePoint rights."""

    def __init__(self, rest: SharePointRest) -> None:
        self._rest = rest

    async def list_pages(self, site_url: str, limit: int | None = None) -> str:
        """The pages of a site (https://<tenant>.sharepoint.com/sites/<site>), newest
        change first: number (page_id), title, file name and link. `complete` says
        whether that is all of them."""
        site = self._rest.site(site_url)
        most = max(1, min(limit or int(SETTINGS["max_listed"]), int(SETTINGS["max_listed"])))
        library = quote(f"'{urlsplit(site).path}/SitePages'", safe="")
        data = await self._rest.call(
            "GET",
            site,
            f"web/GetList(@a)/items?@a={library}&$select=Id,Title,FileLeafRef,"
            f"PromotedState,Modified&$orderby=Modified%20desc&$top={most}",
        )
        rows = [
            _row(
                {
                    **item,
                    "FileName": item.get("FileLeafRef"),
                    "AbsoluteUrl": f"{site}/SitePages/{quote(item.get('FileLeafRef') or '')}",
                }
            )
            for item in data.get("value") or []
        ]
        return _json({"pages": rows, "complete": not data.get("odata.nextLink")})

    async def read_page(self, site_url: str, page_id: int, raw: bool = False) -> str:
        """A page's title and its content as text, block by block, web parts named.
        `raw` gives every block as SharePoint holds it (CanvasContent1): copy a web
        part's `webPartId` and `webPartData` from there to make one like it."""
        site = self._rest.site(site_url)
        page = await self._rest.call("GET", site, f"sitepages/pages({_page_id(page_id)})")
        controls = json.loads(page.get("CanvasContent1") or "[]")
        if raw:
            return _json({**_row(page), "controls": controls})
        parts = []
        for c in controls:
            if c.get("controlType") == 4:
                text = page_text(c.get("innerHTML") or "")
                if text:
                    parts.append(text)
            elif c.get("controlType") == 3:
                data = c.get("webPartData") or {}
                if c.get("webPartId") == EMBED:
                    src = re.search(
                        r'src="([^"]+)"', (data.get("properties") or {}).get("embedCode") or ""
                    )
                    parts.append(f"[embed: {src.group(1) if src else 'embed code'}]")
                else:
                    parts.append(f"[web part: {data.get('title') or c.get('webPartId')}]")
        return _json({**_row(page), "text": _cut("\n\n".join(parts))})

    async def create_page(
        self, site_url: str, title: str, sections: list[str | dict[str, Any]]
    ) -> str:
        """Creates a page on a site as a draft. `sections`, top to bottom, each one of:
        - HTML text: a full-width text block, simple HTML only (h2 to h4, p, ul, ol,
          li, table, a, strong, em, blockquote, pre, code).
        - a block: {"html": …}; {"embed": "https://…" or "<iframe …>", "height": 600}
          (an iframe; its address must be allowed on the site, see the README);
          {"web_part": name, "properties": {…}, "server_processed_content": {…},
          "data_version": "…", "title": "…"} with name one of embed, image,
          image_gallery, button, call_to_action, quick_links, link_preview,
          document_embed, youtube, bing_maps, people, org_chart, divider, spacer, or
          any webPartId (copy properties from read_page(raw=true) of a page that has
          one).
        - {"layout": oneColumn | twoColumns | threeColumns | oneThirdLeftColumn |
          oneThirdRightColumn | fullWidth, "emphasis": none | neutral | soft | strong,
          "columns": [[block, …], …]}, one list of blocks per column.
        Only the author sees the draft: publish_page makes it visible. A human
        approves it first."""
        controls = canvas_content(sections)
        if not title.strip():
            raise PagesError("give the page a title")
        site = self._rest.site(site_url)
        page = await self._rest.call(
            "POST", site, "sitepages/pages", {"PageLayoutType": "Article", "PromotedState": 0}
        )
        number = page.get("Id")
        if number is None:
            raise PagesError("SharePoint created no page (no Id in its answer)")
        await self._save(site, page, title, controls)
        return await self._show(site, number)

    async def update_page(
        self,
        site_url: str,
        page_id: int,
        title: str | None = None,
        sections: list[str | dict[str, Any]] | None = None,
    ) -> str:
        """Changes a page's title, or replaces its whole content with `sections` (as
        in create_page). The change is a draft until publish_page. A human approves
        it first."""
        if not title and sections is None:
            raise PagesError("say what to change: title or sections")
        controls = canvas_content(sections) if sections is not None else None
        site = self._rest.site(site_url)
        page = await self._rest.call("GET", site, f"sitepages/pages({_page_id(page_id)})")
        if controls is None:
            controls = json.loads(page.get("CanvasContent1") or "[]")
        await self._save(site, page, title or page.get("Title") or "", controls)
        return await self._show(site, page["Id"])

    async def publish_page(self, site_url: str, page_id: int) -> str:
        """Publishes a page's draft, so everybody who may open the site sees it. A
        human approves it first."""
        site = self._rest.site(site_url)
        number = _page_id(page_id)
        await self._rest.call("POST", site, f"sitepages/pages({number})/publish")
        return await self._show(site, number)

    async def _save(
        self, site: str, page: dict[str, Any], title: str, controls: list[dict[str, Any]]
    ) -> None:
        number = page["Id"]
        if not page.get("IsPageCheckedOutToCurrentUser"):
            await self._rest.call("POST", site, f"sitepages/pages({number})/checkoutpage")
        await self._rest.call(
            "POST",
            site,
            f"sitepages/pages({number})/savepage",
            {
                "Title": title,
                "CanvasContent1": json.dumps(controls, ensure_ascii=False),
                "LayoutWebpartsContent": json.dumps(title_area(title), ensure_ascii=False),
                "AuthorByline": page.get("AuthorByline") or [],
                "Description": page.get("Description") or "",
                "TopicHeader": page.get("TopicHeader") or "",
            },
            match=True,
        )

    async def _show(self, site: str, number: int) -> str:
        page = await self._rest.call("GET", site, f"sitepages/pages({number})")
        return _json(_row(page))


READING = ["list_pages", "read_page"]
WRITING = ["create_page", "update_page", "publish_page"]


def server(pages: Pages) -> MCPServer:
    mcp = MCPServer("sharepoint-pages")
    for name in READING + ([] if SETTINGS["read_only"] else WRITING):
        mcp.tool()(getattr(pages, name))
    return mcp


if __name__ == "__main__":
    if sys.argv[1:2]:
        raise SystemExit(f"unknown command {sys.argv[1]}")
    server(
        Pages(
            SharePointRest(
                os.environ.get("AIOS_ACCESS_TOKEN"),
                token_file=os.environ.get("AIOS_ACCESS_TOKEN_FILE"),
            )
        )
    ).run()
