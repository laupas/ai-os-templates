"""The connector's own tests, against a fake LinkedIn API. Run them with ai-os's
Python, in the ai-os clone: `uv run pytest <config>/code/linkedin/tests`."""

import base64
import json
import os
import sys
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

SERVER = Path(__file__).parents[1] / "server.py"
sys.path.insert(0, str(SERVER.parent))
os.environ["LINKEDIN_ALLOW_PRIVATE_IMAGES"] = "1"  # the fake image host is local

import server as linkedin  # noqa: E402

ME = {"sub": "782bbtaQ", "name": "Ada Lovelace", "email": "ada@example.com"}
PNG = b"\x89PNG\r\n\x1a\nfake"


class FakeLinkedIn:
    """Records each request and answers from `answers`, keyed by method and path."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.answers: dict[str, tuple] = {}
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._handle)
        self.server = TestServer(app)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        key = f"{request.method} {request.rel_url.path}"
        is_json = request.content_type == "application/json"
        self.requests.append(
            {
                "key": key,
                "raw_path": request.raw_path,
                "query": dict(request.query),
                "body": json.loads(raw) if raw and is_json else raw,
                "headers": dict(request.headers),
            }
        )
        status, answer, *rest = self.answers.get(key, (200, {}))
        headers = rest[0] if rest else None
        if isinstance(answer, bytes):
            return web.Response(body=answer, status=status, headers=headers)
        return web.json_response(answer, status=status, headers=headers)

    @property
    def base(self) -> str:
        return str(self.server.make_url("")).rstrip("/")


@pytest.fixture
async def api():  # type: ignore[no-untyped-def]
    fake = FakeLinkedIn()
    await fake.server.start_server()
    fake.answers["GET /v2/userinfo"] = (200, ME)
    fake.answers["POST /v2/ugcPosts"] = (201, {}, {"X-RestLi-Id": "urn:li:share:7001"})
    yield fake
    await fake.server.close()


def _tools(fake: FakeLinkedIn, token: str | None = "tok") -> linkedin.Tools:
    return linkedin.Tools(linkedin.LinkedIn(token, fake.base))


def _post(fake: FakeLinkedIn) -> dict:
    return next(r for r in fake.requests if r["key"] == "POST /v2/ugcPosts")["body"]


async def test_without_a_sign_in_nothing_is_called(api) -> None:
    with pytest.raises(linkedin.LinkedInError, match="not signed in"):
        await _tools(api, token=None).create_post("Hello")
    assert api.requests == []


async def test_whoami_gives_the_member_and_their_urn(api) -> None:
    me = json.loads(await _tools(api).whoami())
    assert me["name"] == "Ada Lovelace" and me["person_urn"] == "urn:li:person:782bbtaQ"
    assert api.requests[0]["headers"]["Authorization"] == "Bearer tok"
    assert api.requests[0]["headers"]["X-Restli-Protocol-Version"] == "2.0.0"


async def test_a_text_post_is_published_as_the_member(api) -> None:
    answer = json.loads(await _tools(api).create_post("Hello LinkedIn"))
    assert answer == {
        "post_urn": "urn:li:share:7001",
        "url": "https://www.linkedin.com/feed/update/urn:li:share:7001/",
        "visibility": "PUBLIC",
        "kind": "none",
        "pictures": 0,
    }
    assert _post(api) == {
        "author": "urn:li:person:782bbtaQ",
        "lifecycleState": "PUBLISHED",
        "specificContent": {
            "com.linkedin.ugc.ShareContent": {
                "shareCommentary": {"text": "Hello LinkedIn"},
                "shareMediaCategory": "NONE",
            }
        },
        "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
    }


async def test_a_post_for_connections_only(api) -> None:
    await _tools(api).create_post("Just for you", visibility="CONNECTIONS")
    assert _post(api)["visibility"] == {"com.linkedin.ugc.MemberNetworkVisibility": "CONNECTIONS"}


async def test_the_default_visibility_comes_from_the_settings(api, monkeypatch) -> None:
    monkeypatch.setitem(linkedin.SETTINGS, "default_visibility", "CONNECTIONS")
    answer = json.loads(await _tools(api).create_post("Quiet"))
    assert answer["visibility"] == "CONNECTIONS"


async def test_a_link_is_shared_as_an_article(api) -> None:
    await _tools(api).create_post(
        "Worth reading", link_url="https://example.com/a", link_title="A", link_description="B"
    )
    content = _post(api)["specificContent"]["com.linkedin.ugc.ShareContent"]
    assert content["shareMediaCategory"] == "ARTICLE"
    assert content["media"] == [
        {
            "status": "READY",
            "originalUrl": "https://example.com/a",
            "title": {"text": "A"},
            "description": {"text": "B"},
        }
    ]


async def test_an_image_is_registered_uploaded_and_posted(api, monkeypatch) -> None:
    upload = f"{api.base}/upload/abc"
    api.answers["GET /img.png"] = (200, PNG, {"Content-Type": "image/png"})
    api.answers["POST /v2/assets"] = (
        200,
        {
            "value": {
                "asset": "urn:li:digitalmediaAsset:C1",
                "uploadMechanism": {
                    "com.linkedin.digitalmedia.uploading.MediaUploadHttpRequest": {
                        "uploadUrl": upload,
                        "headers": {},
                    }
                },
            }
        },
    )

    async def fetch(url: str) -> tuple[bytes, str]:
        assert url == "https://images.example.com/img.png"
        return await _fetch_local(api.base + "/img.png")

    monkeypatch.setattr(linkedin, "_fetch_image", fetch)
    await _tools(api).create_post("A picture", image_url="https://images.example.com/img.png")
    register = next(r for r in api.requests if r["key"] == "POST /v2/assets")
    assert register["query"] == {"action": "registerUpload"}
    assert register["body"]["registerUploadRequest"]["owner"] == "urn:li:person:782bbtaQ"
    put = next(r for r in api.requests if r["key"] == "PUT /upload/abc")
    assert put["body"] == PNG and put["headers"]["Content-Type"] == "image/png"
    content = _post(api)["specificContent"]["com.linkedin.ugc.ShareContent"]
    assert content["shareMediaCategory"] == "IMAGE"
    assert content["media"] == [{"status": "READY", "media": "urn:li:digitalmediaAsset:C1"}]


async def _fetch_local(url: str) -> tuple[bytes, str]:
    """The image from the fake: `_fetch_image` takes only https, the fake serves http."""
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        return await response.read(), response.headers["Content-Type"]


async def test_an_upload_address_outside_linkedin_is_refused(api) -> None:
    with pytest.raises(linkedin.LinkedInError, match="outside LinkedIn"):
        await linkedin.LinkedIn("tok", api.base).upload("https://evil.example/x", b"", "image/png")
    assert linkedin._linkedin_host("https://www.linkedin.com/dms/up", api.base)
    assert not linkedin._linkedin_host("https://linkedin.com.evil.example/", api.base)
    assert not linkedin._linkedin_host("http://www.linkedin.com/", api.base)


async def test_images_only_from_public_https_addresses() -> None:
    with pytest.raises(linkedin.LinkedInError, match="https"):
        await linkedin._fetch_image("http://example.com/a.png")
    with pytest.raises(linkedin.LinkedInError, match="https"):
        await linkedin._fetch_image("file:///etc/passwd")
    assert not linkedin._public_address("127.0.0.1")
    assert not linkedin._public_address("10.0.0.1")
    assert not linkedin._public_address("169.254.169.254")


async def test_a_post_is_checked_before_anything_is_called(api) -> None:
    tools = _tools(api)
    with pytest.raises(linkedin.LinkedInError, match="needs text"):
        await tools.create_post("  ")
    with pytest.raises(linkedin.LinkedInError, match="3000"):
        await tools.create_post("x" * 3001)
    with pytest.raises(linkedin.LinkedInError, match="not both"):
        await tools.create_post("x", link_url="https://a.example", image_url="https://b.example")
    with pytest.raises(linkedin.LinkedInError, match="PUBLIC or CONNECTIONS"):
        await tools.create_post("x", visibility="EVERYONE")  # type: ignore[arg-type]
    assert api.requests == []


async def test_a_post_is_deleted_by_urn_or_link(api) -> None:
    await _tools(api).delete_post("https://www.linkedin.com/feed/update/urn:li:share:7001/")
    await _tools(api).delete_post("urn:li:ugcPost:42")
    paths = [(r["key"].split()[0], r["raw_path"]) for r in api.requests]
    assert paths == [  # encoded on the wire: Rest.li refuses a bare URN in a path
        ("DELETE", "/v2/ugcPosts/urn%3Ali%3Ashare%3A7001"),
        ("DELETE", "/v2/ugcPosts/urn%3Ali%3AugcPost%3A42"),
    ]
    with pytest.raises(linkedin.LinkedInError, match="say which post"):
        await _tools(api).delete_post("the last one")


async def test_an_expired_sign_in_says_to_sign_in_again(api) -> None:
    api.answers["GET /v2/userinfo"] = (401, {"message": "Expired"})
    with pytest.raises(linkedin.LinkedInError, match="sign in again"):
        await _tools(api).whoami()


async def test_linkedin_errors_are_passed_on(api) -> None:
    api.answers["POST /v2/ugcPosts"] = (422, {"message": "Content is a duplicate"})
    with pytest.raises(linkedin.LinkedInError, match="422: Content is a duplicate"):
        await _tools(api).create_post("Again")


ORG = "urn:li:organization:121344032"


def _page(fake: FakeLinkedIn) -> linkedin.Tools:
    fake.answers["POST /rest/posts"] = (201, {}, {"x-restli-id": "urn:li:share:9001"})
    return linkedin.Tools(linkedin.LinkedIn("tok", fake.base), organization="121344032")


def _sent(fake: FakeLinkedIn, key: str) -> dict:
    return next(r for r in fake.requests if r["key"] == key)


async def test_the_page_is_read_from_its_number_urn_or_link() -> None:
    for value in ["121344032", ORG, "https://www.linkedin.com/company/121344032/admin/dashboard/"]:
        assert linkedin._organization(value) == ORG
    assert linkedin._organization("") is None


async def test_a_bad_page_setting_is_said_on_every_call(api) -> None:
    tools = linkedin.Tools(linkedin.LinkedIn("tok", api.base), organization="helpino")
    with pytest.raises(linkedin.LinkedInError, match="organization_id"):
        await tools.create_post("Hi")
    assert api.requests == []


async def test_whoami_as_a_page_names_the_page(api) -> None:
    api.answers["GET /rest/organizations/121344032"] = (
        200,
        {"localizedName": "Helpino AI", "vanityName": "helpino-ai"},
    )
    page = json.loads(await _page(api).whoami())
    assert page["name"] == "Helpino AI" and page["page_urn"] == ORG
    assert page["posts_as"] == "page"
    sent = api.requests[0]["headers"]
    assert sent["LinkedIn-Version"] == "202611" and sent["X-Restli-Protocol-Version"] == "2.0.0"


async def test_a_page_posts_as_the_page_with_escaped_text(api) -> None:
    answer = json.loads(await _page(api).create_post("Hello (world) *now* #AI @you"))
    assert answer["post_urn"] == "urn:li:share:9001" and answer["posted_as"] == ORG
    body = _sent(api, "POST /rest/posts")["body"]
    assert body["author"] == ORG and body["visibility"] == "PUBLIC"
    assert body["commentary"] == "Hello \\(world\\) \\*now\\* #AI \\@you"
    assert body["lifecycleState"] == "PUBLISHED" and "content" not in body
    assert not any(r["key"] == "GET /v2/userinfo" for r in api.requests)


async def test_a_page_does_not_post_for_connections_only(api) -> None:
    with pytest.raises(linkedin.LinkedInError, match="publicly"):
        await _page(api).create_post("x", visibility="CONNECTIONS")


async def test_a_page_link_card_takes_the_image_as_its_picture(api, monkeypatch) -> None:
    upload = f"{api.base}/upload/img"
    api.answers["POST /rest/images"] = (
        200,
        {"value": {"uploadUrl": upload, "image": "urn:li:image:C9"}},
    )

    async def fetch(url: str) -> tuple[bytes, str]:
        return PNG, "image/png"

    monkeypatch.setattr(linkedin, "_fetch_image", fetch)
    await _page(api).create_post(
        "Read this", link_url="https://helpino.ai/blog", image_url="https://x.example/a.png"
    )
    init = _sent(api, "POST /rest/images")
    assert init["query"] == {"action": "initializeUpload"}
    assert init["body"] == {"initializeUploadRequest": {"owner": ORG}}
    assert _sent(api, "PUT /upload/img")["body"] == PNG
    assert _sent(api, "POST /rest/posts")["body"]["content"] == {
        "article": {
            "source": "https://helpino.ai/blog",
            "title": "https://helpino.ai/blog",
            "thumbnail": "urn:li:image:C9",
        }
    }


async def test_a_page_image_post_carries_alt_text(api, monkeypatch) -> None:
    api.answers["POST /rest/images"] = (
        200,
        {"value": {"uploadUrl": f"{api.base}/upload/i", "image": "urn:li:image:C1"}},
    )

    async def fetch(url: str) -> tuple[bytes, str]:
        return PNG, "image/png"

    monkeypatch.setattr(linkedin, "_fetch_image", fetch)
    await _page(api).create_post("Look", image_url="https://x.example/a.png", image_description="A")
    content = _sent(api, "POST /rest/posts")["body"]["content"]
    assert content == {"media": {"id": "urn:li:image:C1", "altText": "A"}}


DATA_PNG = "data:image/png;base64," + base64.b64encode(PNG).decode()
DATA_GIF = "data:image/gif;base64," + base64.b64encode(b"GIF89a").decode()


async def test_pictures_from_the_conversation_make_a_member_gallery(api) -> None:
    uploads = iter(["C1", "C2"])

    def register() -> None:
        asset = next(uploads)
        api.answers["POST /v2/assets"] = (
            200,
            {
                "value": {
                    "asset": f"urn:li:digitalmediaAsset:{asset}",
                    "uploadMechanism": {
                        "com.linkedin.digitalmedia.uploading.MediaUploadHttpRequest": {
                            "uploadUrl": f"{api.base}/upload/{asset}"
                        }
                    },
                }
            },
        )

    register()
    tools = _tools(api)
    original = tools._upload

    async def upload(person: str, data: bytes, kind: str) -> str:
        asset = await original(person, data, kind)
        if asset.endswith("C1"):
            register()
        return asset

    tools._upload = upload  # type: ignore[method-assign]
    answer = json.loads(
        await tools.create_post(
            "Two", image_url=DATA_PNG, image_description="first", more_images=[DATA_GIF]
        )
    )
    assert answer["pictures"] == 2
    assert _sent(api, "PUT /upload/C1")["body"] == PNG
    put = _sent(api, "PUT /upload/C2")
    assert put["body"] == b"GIF89a" and put["headers"]["Content-Type"] == "image/gif"
    content = _post(api)["specificContent"]["com.linkedin.ugc.ShareContent"]
    assert content["shareMediaCategory"] == "IMAGE"
    assert [m["media"] for m in content["media"]] == [
        "urn:li:digitalmediaAsset:C1",
        "urn:li:digitalmediaAsset:C2",
    ]
    assert content["media"][0]["description"] == {"text": "first"}


async def test_a_page_gallery_is_a_multi_image_post(api) -> None:
    api.answers["POST /rest/images"] = (
        200,
        {"value": {"uploadUrl": f"{api.base}/upload/i", "image": "urn:li:image:C1"}},
    )
    await _page(api).create_post(
        "Look", image_url=DATA_PNG, image_description="A", more_images=[DATA_PNG]
    )
    content = _sent(api, "POST /rest/posts")["body"]["content"]
    assert content == {
        "multiImage": {
            "images": [{"id": "urn:li:image:C1", "altText": "A"}, {"id": "urn:li:image:C1"}]
        }
    }


@pytest.mark.parametrize(
    ("value", "words"),
    [
        ("data:text/html;charset=utf-8;base64,PGgxPg==", "document"),
        ("data:image/png;base64,***", "base64"),
        ("data:image/png,raw", "base64"),
        ("aios:image/" + "a" * 16, "2.28.0"),
    ],
)
async def test_what_is_no_picture_is_refused_before_posting(api, value: str, words: str) -> None:
    with pytest.raises(linkedin.LinkedInError, match=words):
        await _tools(api).create_post("x", image_url=value)
    assert not api.requests


async def test_a_gallery_is_checked_before_posting(api) -> None:
    tools = _tools(api)
    with pytest.raises(linkedin.LinkedInError, match="at most 20"):
        await tools.create_post("x", image_url=DATA_PNG, more_images=[DATA_PNG] * 20)
    with pytest.raises(linkedin.LinkedInError, match="one picture"):
        await tools.create_post(
            "x", link_url="https://a.example", image_url=DATA_PNG, more_images=[DATA_PNG]
        )
    assert not api.requests


async def test_a_page_deletes_through_the_posts_api(api) -> None:
    await _page(api).delete_post("urn:li:share:9001")
    sent = api.requests[0]
    assert (sent["key"].split()[0], sent["raw_path"]) == (
        "DELETE",
        "/rest/posts/urn%3Ali%3Ashare%3A9001",
    )
    assert sent["headers"]["X-RestLi-Method"] == "DELETE"


async def test_a_page_lists_its_posts(api) -> None:
    api.answers["GET /rest/posts"] = (
        200,
        {
            "elements": [
                {
                    "id": "urn:li:share:1",
                    "commentary": "Hi",
                    "publishedAt": 1765000000000,
                    "lifecycleState": "PUBLISHED",
                    "visibility": "PUBLIC",
                    "content": {"article": {}},
                }
            ]
        },
    )
    listed = json.loads(await _page(api).list_posts(limit=5))
    assert listed["complete"] is True
    assert listed["posts"][0]["post_urn"] == "urn:li:share:1"
    assert listed["posts"][0]["published_at"] == "2025-12-06T05:46:40Z"
    assert listed["posts"][0]["carries"] == ["article"]
    sent = api.requests[0]
    assert "author=urn%3Ali%3Aorganization%3A121344032&q=author&count=5" in sent["raw_path"]
    assert sent["headers"]["X-RestLi-Method"] == "FINDER"


async def test_a_page_reads_and_answers_comments(api) -> None:
    comment = "urn:li:comment:(urn:li:activity:7,42)"
    path = "/rest/socialActions/urn:li:share:1/comments"
    api.answers[f"GET {path}"] = (
        200,
        {
            "elements": [
                {
                    "commentUrn": comment,
                    "actor": "urn:li:person:x",
                    "message": {"text": "Nice"},
                    "created": {"time": 1765000000000},
                }
            ]
        },
    )
    tools = _page(api)
    listed = json.loads(await tools.list_comments("urn:li:share:1"))
    assert listed["comments"][0] == {
        "comment_urn": comment,
        "by": "urn:li:person:x",
        "text": "Nice",
        "at": "2025-12-06T05:46:40Z",
        "reply_to": None,
    }
    await tools.create_comment("urn:li:share:1", "Thanks!", reply_to=comment)
    sent = api.requests[-1]
    encoded = linkedin.quote(comment, safe="")
    assert sent["raw_path"] == f"/rest/socialActions/{encoded}/comments"
    assert sent["body"] == {
        "actor": ORG,
        "object": "urn:li:share:1",
        "message": {"text": "Thanks!"},
        "parentComment": comment,
    }


async def test_a_member_connector_reads_nothing(api) -> None:
    with pytest.raises(linkedin.LinkedInError, match="company page"):
        await _tools(api).list_posts()
    assert api.requests == []


async def _offered(settings: dict) -> list[str]:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER)],
        env={"AIOS_CONNECTOR_SETTINGS": json.dumps(settings), "PATH": os.environ["PATH"]},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        return sorted(t.name for t in (await session.list_tools()).tools)


async def test_a_page_connector_offers_the_reading_tools() -> None:
    assert await _offered({}) == sorted(linkedin.TOOLS)
    page = await _offered({"organization_id": "121344032"})
    assert page == sorted(linkedin.TOOLS + linkedin.PAGE_TOOLS)


async def test_the_server_offers_the_three_tools() -> None:
    params = StdioServerParameters(
        command=sys.executable, args=[str(SERVER)], env={"PATH": os.environ["PATH"]}
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = sorted(t.name for t in (await session.list_tools()).tools)
        result = await session.call_tool("create_post", {"text": "Hi"})
    assert tools == sorted(linkedin.TOOLS)
    assert result.is_error and "not signed in" in result.content[0].text
