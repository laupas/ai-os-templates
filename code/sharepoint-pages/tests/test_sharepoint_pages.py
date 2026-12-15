"""The connector's own tests, against a fake SharePoint. Run them with ai-os's
Python, in the ai-os clone: `uv run pytest <config>/code/sharepoint-pages/tests`."""

import json
import os
import sys
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

SERVER = Path(__file__).parents[1] / "server.py"
sys.path.insert(0, str(SERVER.parent))

import server as pages  # noqa: E402

HOST = "contoso.sharepoint.com"
SITE = f"https://{HOST}/sites/Digital-Public"
API = "/sites/Digital-Public/_api/"


class FakeSharePoint:
    """Records each request and answers from `answers`, keyed by method and path."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.answers: dict[str, tuple[int, dict]] = {}
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._handle)
        self.server = TestServer(app)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        key = f"{request.method} {request.rel_url.path}"
        self.requests.append(
            {
                "key": key,
                "query": dict(request.query),
                "body": json.loads(raw) if raw else None,
                "auth": request.headers.get("Authorization"),
                "if_match": request.headers.get("IF-MATCH"),
            }
        )
        status, answer = self.answers.get(key, (200, {}))
        return web.json_response(answer, status=status)


@pytest.fixture
async def sp():  # type: ignore[no-untyped-def]
    fake = FakeSharePoint()
    await fake.server.start_server()
    yield fake
    await fake.server.close()


def _pages(fake: FakeSharePoint, token: str | None = "tok") -> pages.Pages:
    base = str(fake.server.make_url("")).rstrip("/")
    return pages.Pages(pages.SharePointRest(token, HOST, base))


PAGE = {
    "Id": 7,
    "Title": "Q3",
    "FileName": "Q3.aspx",
    "AbsoluteUrl": f"{SITE}/SitePages/Q3.aspx",
    "PromotedState": 0,
    "IsPageCheckedOutToCurrentUser": True,
}


def test_a_site_on_another_host_gets_no_token() -> None:
    rest = pages.SharePointRest("tok", HOST)
    assert rest.site(f"{SITE}/SitePages/Home.aspx") == SITE
    assert rest.site(f"https://{HOST.upper()}/") == f"https://{HOST}"
    for wrong in ("https://evil.example/sites/x", f"http://{HOST}/sites/x"):
        with pytest.raises(pages.PagesError, match="must be on https://contoso"):
            rest.site(wrong)
    with pytest.raises(pages.PagesError, match="SHAREPOINT_HOST is not set"):
        pages.SharePointRest("tok", "").site(SITE)


async def test_without_a_sign_in_nothing_is_called(sp) -> None:
    with pytest.raises(pages.PagesError, match="not signed in"):
        await _pages(sp, token=None).list_pages(SITE)
    assert sp.requests == []


def test_sections_become_canvas_controls_in_zones_and_columns() -> None:
    controls = pages.canvas_content(
        [
            "<h2>Intro</h2>",
            {
                "layout": "oneThirdLeftColumn",
                "emphasis": "strong",
                "columns": [[], [{"embed": "https://x.example/report.html", "height": 800}]],
            },
        ]
    )
    text, empty, embed, settings = controls
    assert text["controlType"] == 4 and text["innerHTML"] == "<h2>Intro</h2>"
    assert text["position"] == {
        "zoneIndex": 1,
        "sectionIndex": 1,
        "controlIndex": 1,
        "sectionFactor": 12,
        "layoutIndex": 1,
    }
    assert text["emphasis"] == {} and text["anchorComponentId"] == text["id"]
    assert "controlType" not in empty
    assert empty["position"]["sectionFactor"] == 4 and empty["emphasis"] == {"zoneEmphasis": 3}
    assert embed["controlType"] == 3 and embed["webPartId"] == pages.EMBED
    assert embed["position"]["zoneIndex"] == 2 and embed["position"]["sectionFactor"] == 8
    data = embed["webPartData"]
    assert data["id"] == pages.EMBED and data["instanceId"] == embed["id"]
    assert data["properties"]["embedCode"] == (
        '<iframe src="https://x.example/report.html" width="100%" height="800" '
        'frameborder="0" allowfullscreen></iframe>'
    )
    assert data["properties"]["cachedEmbedCode"] == data["properties"]["embedCode"]
    assert settings == {
        "controlType": 0,
        "pageSettingsSlice": {"isDefaultDescription": True, "isDefaultThumbnail": True},
    }


def test_a_web_part_is_copied_as_given() -> None:
    (control, _) = pages.canvas_content(
        [
            {
                "web_part": "Quick Links",
                "properties": {"items": [1]},
                "server_processed_content": {"links": {"a": "b"}},
                "data_version": "2.2",
                "title": "Links",
            }
        ]
    )
    assert control["webPartId"] == pages.WEB_PARTS["quick_links"]
    data = control["webPartData"]
    assert data["dataVersion"] == "2.2" and data["properties"] == {"items": [1]}
    assert data["serverProcessedContent"]["links"] == {"a": "b"}
    assert data["serverProcessedContent"]["htmlStrings"] == {}


def test_what_sharepoint_would_drop_is_refused() -> None:
    cases = [
        (["<p>a</p><script>x</script>"], "<script>"),
        ([{"html": "<iframe src='x'></iframe>"}], "embed"),
        ([{"embed": "http://plain.example"}], "https:// address or embed code"),
        ([{"embed": "<iframe src='x'></iframe><script>1</script>"}], "script"),
        ([{"web_part": "hero"}], "unknown web part 'hero'"),
        ([{"layout": "threeColumns", "columns": [["a"]]}], "has 3 columns, not 1"),
        ([{"emphasis": "loud", "columns": [["a"]]}], "emphasis 'loud'"),
        ([" ", {"columns": [[]]}], "at least one section"),
    ]
    for sections, message in cases:
        with pytest.raises(pages.PagesError, match=message):
            pages.canvas_content(sections)


async def test_a_page_is_created_saved_as_draft_and_shown(sp) -> None:
    sp.answers[f"POST {API}sitepages/pages"] = (201, {**PAGE, "Title": ""})
    sp.answers[f"GET {API}sitepages/pages(7)"] = (200, PAGE)
    shown = json.loads(
        await _pages(sp).create_page(SITE, "Q3 report", [{"embed": "<iframe src='a'></iframe>"}])
    )
    keys = [r["key"] for r in sp.requests]
    assert keys == [
        f"POST {API}sitepages/pages",
        f"POST {API}sitepages/pages(7)/savepage",
        f"GET {API}sitepages/pages(7)",
    ]
    assert sp.requests[0]["body"] == {"PageLayoutType": "Article", "PromotedState": 0}
    save = sp.requests[1]
    assert save["if_match"] == "*" and save["auth"] == "Bearer tok"
    assert save["body"]["Title"] == "Q3 report"
    controls = json.loads(save["body"]["CanvasContent1"])
    assert controls[0]["webPartId"] == pages.EMBED
    layout = json.loads(save["body"]["LayoutWebpartsContent"])
    assert layout[0]["id"] == pages.TITLE_AREA and layout[0]["properties"]["title"] == "Q3 report"
    assert shown == {
        "page_id": 7,
        "title": "Q3",
        "file": "Q3.aspx",
        "news": False,
        "modified": None,
        "version": None,
        "link": f"{SITE}/SitePages/Q3.aspx",
    }


async def test_a_page_not_checked_out_is_checked_out_first(sp) -> None:
    sp.answers[f"GET {API}sitepages/pages(7)"] = (
        200,
        {**PAGE, "IsPageCheckedOutToCurrentUser": False, "CanvasContent1": "[1]"},
    )
    await _pages(sp).update_page(SITE, 7, title="New")
    keys = [r["key"] for r in sp.requests]
    assert keys[1] == f"POST {API}sitepages/pages(7)/checkoutpage"
    assert sp.requests[2]["body"]["CanvasContent1"] == "[1]"
    assert sp.requests[2]["body"]["Title"] == "New"


async def test_publish_posts_publish(sp) -> None:
    sp.answers[f"GET {API}sitepages/pages(7)"] = (200, PAGE)
    await _pages(sp).publish_page(SITE, 7)
    assert sp.requests[0]["key"] == f"POST {API}sitepages/pages(7)/publish"


async def test_pages_are_listed_from_the_site_pages_library(sp) -> None:
    sp.answers[f"GET {API}web/GetList(@a)/items"] = (
        200,
        {"value": [{"Id": 3, "Title": "Home", "FileLeafRef": "Home page.aspx"}]},
    )
    listed = json.loads(await _pages(sp).list_pages(SITE))
    assert sp.requests[0]["query"]["@a"] == "'/sites/Digital-Public/SitePages'"
    assert sp.requests[0]["query"]["$top"] == "500"
    assert listed["complete"] is True
    assert listed["pages"][0]["link"] == f"{SITE}/SitePages/Home%20page.aspx"


async def test_a_page_is_read_with_embeds_named(sp) -> None:
    controls = pages.canvas_content(["<p>Hello</p>", {"embed": "https://x.example/a"}])
    sp.answers[f"GET {API}sitepages/pages(7)"] = (
        200,
        {**PAGE, "CanvasContent1": json.dumps(controls)},
    )
    page = json.loads(await _pages(sp).read_page(SITE, 7))
    assert page["text"] == "Hello\n\n[embed: https://x.example/a]"
    raw = json.loads(await _pages(sp).read_page(SITE, 7, raw=True))
    assert raw["controls"][1]["webPartId"] == pages.EMBED


async def test_a_refusal_says_why(sp) -> None:
    sp.answers[f"POST {API}sitepages/pages(7)/publish"] = (
        403,
        {"odata.error": {"message": {"value": "Access denied."}}},
    )
    with pytest.raises(pages.PagesError, match="Access denied.*may not edit"):
        await _pages(sp).publish_page(SITE, 7)


async def _tools(settings: dict) -> list[str]:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER)],
        env={"AIOS_CONNECTOR_SETTINGS": json.dumps(settings), "PATH": os.environ["PATH"]},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        return sorted(t.name for t in (await session.list_tools()).tools)


async def test_read_only_offers_only_the_tools_that_read() -> None:
    assert await _tools({"read_only": True}) == sorted(pages.READING)
    assert await _tools({}) == sorted(pages.READING + pages.WRITING)


def test_every_write_is_approved() -> None:
    manifest = (SERVER.parent / "connector.yaml").read_text()
    for name in pages.WRITING:
        assert f"  - {name}\n" in manifest


async def test_the_agent_gets_the_reason_a_tool_failed() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER)],
        env={"PATH": os.environ["PATH"], "SHAREPOINT_HOST": HOST},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("list_pages", {"site_url": SITE})
    assert result.is_error
    assert "not signed in" in result.content[0].text


def test_each_call_takes_the_token_ai_os_has_now(tmp_path) -> None:
    """ai-os rewrites the file with every renewal; a turn outlives its first token."""
    path = tmp_path / "token"
    client = pages.SharePointRest("started", token_file=str(path))
    assert client._token == "started"  # no file yet: what the turn started with
    path.write_text("renewed")
    assert client._token == "renewed"
    path.write_text("renewed again")
    assert client._token == "renewed again"
