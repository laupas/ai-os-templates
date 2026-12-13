"""LinkedIn: posts on the signed-in member's own profile, through LinkedIn's
self-serve "Share on LinkedIn" product (the `w_member_social` permission), or, with
the setting `organization_id`, as a company page the member administers, through the
Community Management API (`w_organization_social`, `r_organization_social`).

ai-os starts it as an MCP session over stdio, for a turn. AIOS_ACCESS_TOKEN is the
access token of the turn's sign-in (the connector's `oauth:` client, each user's own
LinkedIn account). LinkedIn gives self-serve apps no refresh token: an access token
lives 60 days, then the user signs in again. The server keeps nothing: no token, no
data.

As a member, LinkedIn lets these apps write, not read: no feed, no own posts, no
messages, no profiles. As a page, it also reads the page's own posts and their
comments, and comments as the page. Page calls go to LinkedIn's versioned `/rest`
API with the `LinkedIn-Version` of the setting `api_version`; a version lives about a
year.
"""

import ipaddress
import json
import os
import re
import socket
import sys
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import quote, urljoin, urlsplit

import aiohttp
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from yarl import URL

DEFAULTS = {"default_visibility": "PUBLIC", "organization_id": "", "api_version": "202611"}
SETTINGS = DEFAULTS | json.loads(os.environ.get("AIOS_CONNECTOR_SETTINGS") or "{}")
# Only the tests set these: ai-os passes a code connector nothing it does not declare.
API = os.environ.get("LINKEDIN_API_URL") or "https://api.linkedin.com"
OPEN_ADDRESSES = os.environ.get("LINKEDIN_ALLOW_PRIVATE_IMAGES") == "1"
TIMEOUT = aiohttp.ClientTimeout(total=60)
MAX_TEXT = 3000
"""The most characters LinkedIn takes for a post's text."""
MAX_IMAGE = 8 * 1024 * 1024
IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif")
REDIRECTS = 3
POST_URN = re.compile(r"urn:li:(share|ugcPost|activity):\d+")
COMMENT_URN = re.compile(r"urn:li:comment:\((?:urn:li:[A-Za-z]+:\d+),\d+\)")
RESERVED = set("|{}@[]()<>#\\*_~")
"""What LinkedIn's "little text format" reserves in a page post's commentary."""


class LinkedInError(ToolError):
    """What LinkedIn refused, in words an agent can pass on. A ToolError, or the MCP
    server keeps the words to itself and the agent sees only that the tool failed."""


class LinkedIn:
    """Calls LinkedIn's API as the signed-in member."""

    def __init__(self, token: str | None, base: str = API) -> None:
        self._token = token
        self._base = base.rstrip("/")

    async def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        params: dict[str, str] | None = None,
        restli_method: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """One call: LinkedIn's answer and its headers. `path` is sent as written:
        an encoded URN in it (`urn%3Ali%3Ashare%3A1`) must stay encoded, or Rest.li
        answers "Syntax exception in path variables"."""
        if not self._token:
            raise LinkedInError("not signed in to LinkedIn: sign in on the Connectors page")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "X-Restli-Protocol-Version": "2.0.0",
        }
        if path.startswith("/rest/"):
            headers["LinkedIn-Version"] = str(SETTINGS["api_version"])
        if restli_method:
            headers["X-RestLi-Method"] = restli_method
        async with (
            aiohttp.ClientSession(timeout=TIMEOUT) as session,
            session.request(
                method,
                URL(self._base + path, encoded=True),
                json=body,
                params=params,
                headers=headers,
            ) as response,
        ):
            raw = await response.read()
            return _answer(response.status, raw), dict(response.headers)

    async def upload(self, url: str, data: bytes, content_type: str) -> None:
        """The image itself, to the address LinkedIn gave for it. The token goes only
        to LinkedIn's own hosts."""
        if not _linkedin_host(url, self._base):
            raise LinkedInError("LinkedIn gave an upload address outside LinkedIn; stopped")
        headers = {"Authorization": f"Bearer {self._token}", "Content-Type": content_type}
        async with (
            aiohttp.ClientSession(timeout=TIMEOUT) as session,
            session.put(url, data=data, headers=headers) as response,
        ):
            raw = await response.read()
            if response.status >= 400:
                _answer(response.status, raw)


def _answer(status: int, raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {"value": data}
    if status == 401:
        raise LinkedInError(
            "LinkedIn refused the sign-in (401): its sign-ins last 60 days; sign in again "
            "on the Connectors page"
        )
    if status >= 400:
        message = data.get("message") or raw.decode(errors="replace")[:300]
        if status == 403:
            message += (
                " (403: the app or the sign-in lacks the permission; the connector needs "
                "the products Share on LinkedIn and Sign In with LinkedIn using OpenID "
                "Connect)"
            )
        if status == 429:
            message += " (429: LinkedIn allows 150 calls per member and day)"
        raise LinkedInError(f"LinkedIn answered {status}: {message}")
    return data


def _linkedin_host(url: str, base: str) -> bool:
    parts = urlsplit(url)
    if url.startswith(base + "/"):
        return True
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "linkedin.com" or host.endswith(".linkedin.com"))


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _public_address(host: str) -> bool:
    """Whether every address of `host` is on the public internet, so an image link
    cannot reach into the installation's own network."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            return False
    return bool(infos)


async def _fetch_image(url: str) -> tuple[bytes, str]:
    """An image from a public https address: its bytes and type."""
    for _ in range(REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise LinkedInError("an image is given by an https address")
        if not OPEN_ADDRESSES and not _public_address(parts.hostname):
            raise LinkedInError("the image's address is not on the public internet")
        async with (
            aiohttp.ClientSession(timeout=TIMEOUT) as session,
            session.get(url, allow_redirects=False) as response,
        ):
            if response.status in (301, 302, 303, 307, 308) and "Location" in response.headers:
                url = urljoin(url, response.headers["Location"])
                continue
            if response.status >= 400:
                raise LinkedInError(f"the image could not be loaded ({response.status})")
            kind = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if kind not in IMAGE_TYPES:
                raise LinkedInError(f"LinkedIn takes JPEG, PNG or GIF images, not {kind or '?'}")
            data = await response.content.read(MAX_IMAGE + 1)
            if len(data) > MAX_IMAGE:
                raise LinkedInError("the image is larger than 8 MB")
            return data, kind
    raise LinkedInError("the image's address redirects too often")


def _post_urn(value: str) -> str:
    """A post's URN, from the URN itself or a link to the post."""
    found = POST_URN.search(value or "")
    if not found:
        raise LinkedInError(
            "say which post: its URN (urn:li:share:… or urn:li:ugcPost:…) or its link"
        )
    return found.group(0)


def _post_link(urn: str) -> str:
    return f"https://www.linkedin.com/feed/update/{urn}/"


class Tools:
    """The tools. Each runs as the signed-in member, or as the page of the setting
    `organization_id`, which LinkedIn lets them act for only as one of its admins."""

    def __init__(self, api: LinkedIn, organization: str | None = None) -> None:
        self._api = api
        self._person: str | None = None
        self._broken: str | None = None
        try:
            self._org = _organization(
                organization if organization is not None else SETTINGS["organization_id"]
            )
        except LinkedInError as error:  # said on every call, not by a server that fails
            self._org, self._broken = None, str(error)

    @property
    def as_page(self) -> bool:
        return self._org is not None

    def _check(self) -> None:
        if self._broken:
            raise LinkedInError(self._broken)

    async def whoami(self) -> str:
        """Who posts: the signed-in LinkedIn member (name, email, URN), or the company
        page this connector posts as (name, URN, link)."""
        self._check()
        if self._org:
            number = self._org.rsplit(":", 1)[1]
            page: dict[str, Any] = {
                "page_urn": self._org,
                "url": f"https://www.linkedin.com/company/{number}/",
                "posts_as": "page",
            }
            try:
                found, _ = await self._api.call("GET", f"/rest/organizations/{number}")
            except LinkedInError as error:
                if "401" in str(error):
                    raise
                page["note"] = f"the page's name could not be read: {error}"
            else:
                page["name"] = found.get("localizedName")
                page["vanity_name"] = found.get("vanityName")
            return _json(page)
        me, _ = await self._api.call("GET", "/v2/userinfo")
        self._person = f"urn:li:person:{me.get('sub')}" if me.get("sub") else None
        return _json(
            {
                "name": me.get("name"),
                "email": me.get("email"),
                "person_urn": self._person,
                "picture": me.get("picture"),
                "locale": me.get("locale"),
                "posts_as": "member",
            }
        )

    async def create_post(
        self,
        text: str,
        visibility: Literal["PUBLIC", "CONNECTIONS"] | None = None,
        link_url: str | None = None,
        link_title: str | None = None,
        link_description: str | None = None,
        image_url: str | None = None,
        image_title: str | None = None,
        image_description: str | None = None,
    ) -> str:
        """Publishes a post on LinkedIn: on the signed-in member's own profile, as them,
        or, when this connector posts as a page (see whoami), as that company page.

        `text` is the post itself (at most 3000 characters, plain text; line breaks,
        emoji, #hashtags work). `visibility`: PUBLIC (anyone) or CONNECTIONS (first-degree
        connections only; members only, a page always posts publicly); left out, the
        connector's default. With `link_url` it shares an article or page as a link card
        (`link_title`, `link_description` optional; a page's card shows only what is
        given, LinkedIn does not read the page). With `image_url` (a public https JPEG,
        PNG or GIF, at most 8 MB) it posts that image; `image_description` is its alt
        text. A member's post carries a link or an image, not both; a page's post with
        both shows the image as the link card's picture. Approved before it goes out.
        """
        self._check()
        text = (text or "").strip()
        if not text:
            raise LinkedInError("a post needs text")
        if len(text) > MAX_TEXT:
            raise LinkedInError(f"LinkedIn takes at most {MAX_TEXT} characters, not {len(text)}")
        if link_url and urlsplit(link_url).scheme not in ("http", "https"):
            raise LinkedInError("a link starts with https:// or http://")
        if self._org:
            if visibility == "CONNECTIONS":
                raise LinkedInError("a page posts publicly: leave visibility out or say PUBLIC")
            return await self._page_post(
                text, link_url, link_title, link_description, image_url, image_description
            )
        if link_url and image_url:
            raise LinkedInError("a post carries a link or an image, not both")
        shown = visibility or SETTINGS["default_visibility"]
        if shown not in ("PUBLIC", "CONNECTIONS"):
            raise LinkedInError("visibility is PUBLIC or CONNECTIONS")
        person = await self._me()
        content: dict[str, Any] = {"shareCommentary": {"text": text}, "shareMediaCategory": "NONE"}
        if link_url:
            content["shareMediaCategory"] = "ARTICLE"
            content["media"] = [_media({"originalUrl": link_url}, link_title, link_description)]
        if image_url:
            data, kind = await _fetch_image(image_url)
            asset = await self._upload(person, data, kind)
            content["shareMediaCategory"] = "IMAGE"
            content["media"] = [_media({"media": asset}, image_title, image_description)]
        body = {
            "author": person,
            "lifecycleState": "PUBLISHED",
            "specificContent": {"com.linkedin.ugc.ShareContent": content},
            "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": shown},
        }
        answer, headers = await self._api.call("POST", "/v2/ugcPosts", body)
        urn = _header(headers, "X-RestLi-Id") or answer.get("id")
        if not urn:
            raise LinkedInError("LinkedIn took the post but did not say its id")
        return _json(
            {
                "post_urn": urn,
                "url": _post_link(urn),
                "visibility": shown,
                "kind": content["shareMediaCategory"].lower(),
            }
        )

    async def delete_post(self, post: str) -> str:
        """Deletes a post, by its URN or its link: one of the member's own, or, as a
        page, one of the page's. Approved first."""
        self._check()
        urn = _post_urn(post)
        if self._org:
            await self._api.call(
                "DELETE", "/rest/posts/" + quote(urn, safe=""), restli_method="DELETE"
            )
        else:
            await self._api.call("DELETE", "/v2/ugcPosts/" + quote(urn, safe=""))
        return _json({"deleted": urn})

    # Only as a page: LinkedIn lets a member's app read nothing.

    async def list_posts(self, limit: int = 10, start: int = 0) -> str:
        """The page's own posts, newest change first: URN, link, text, when, what they
        carry. `limit` up to 100; `start` skips that many, for the next ones."""
        org = self._page()
        count = max(1, min(int(limit or 10), 100))
        path = (
            f"/rest/posts?author={quote(org, safe='')}&q=author&count={count}"
            f"&start={max(0, int(start or 0))}&sortBy=LAST_MODIFIED"
        )
        answer, _ = await self._api.call("GET", path, restli_method="FINDER")
        rows = [
            {
                "post_urn": p.get("id"),
                "url": _post_link(p["id"]) if p.get("id") else None,
                "text": p.get("commentary"),
                "published_at": _when(p.get("publishedAt") or p.get("createdAt")),
                "state": p.get("lifecycleState"),
                "visibility": p.get("visibility"),
                "carries": sorted((p.get("content") or {}).keys()),
            }
            for p in answer.get("elements") or []
        ]
        return _json({"posts": rows, "complete": len(rows) < count})

    async def list_comments(self, post: str, limit: int = 50) -> str:
        """Comments on one of the page's posts (by URN or link): who, what, when, and
        the comment's URN to reply to. `limit` up to 100."""
        self._page()
        urn = _post_urn(post)
        count = max(1, min(int(limit or 50), 100))
        answer, _ = await self._api.call(
            "GET", f"/rest/socialActions/{quote(urn, safe='')}/comments?count={count}"
        )
        rows = [
            {
                "comment_urn": c.get("commentUrn"),
                "by": c.get("actor"),
                "text": (c.get("message") or {}).get("text"),
                "at": _when((c.get("created") or {}).get("time")),
                "reply_to": c.get("parentComment"),
            }
            for c in answer.get("elements") or []
        ]
        return _json({"post_urn": urn, "comments": rows, "complete": len(rows) < count})

    async def create_comment(self, post: str, text: str, reply_to: str | None = None) -> str:
        """Comments on a post (by URN or link) as the page; with `reply_to` (a comment
        URN from list_comments) as a reply to that comment. Approved first."""
        org = self._page()
        urn = _post_urn(post)
        text = (text or "").strip()
        if not text:
            raise LinkedInError("a comment needs text")
        body: dict[str, Any] = {"actor": org, "object": urn, "message": {"text": text}}
        target = urn
        if reply_to:
            found = COMMENT_URN.search(reply_to)
            if not found:
                raise LinkedInError("reply_to is a comment URN as list_comments gives it")
            target = body["parentComment"] = found.group(0)
        answer, headers = await self._api.call(
            "POST", f"/rest/socialActions/{quote(target, safe='')}/comments", body
        )
        return _json(
            {
                "post_urn": urn,
                "comment_urn": answer.get("commentUrn"),
                "comment_id": _header(headers, "X-RestLi-Id") or answer.get("id"),
            }
        )

    # Helpers

    def _page(self) -> str:
        if not self._org:
            raise LinkedInError(
                "only a connector that posts as a company page reads posts and comments: "
                "LinkedIn gives a member's app no reading"
            )
        return self._org

    async def _page_post(
        self,
        text: str,
        link_url: str | None,
        link_title: str | None,
        link_description: str | None,
        image_url: str | None,
        image_description: str | None,
    ) -> str:
        assert self._org
        image = None
        if image_url:
            data, kind = await _fetch_image(image_url)
            image = await self._page_image(data, kind)
        body: dict[str, Any] = {
            "author": self._org,
            "commentary": _little(text),
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        kind_of = "none"
        if link_url:
            article: dict[str, Any] = {"source": link_url, "title": link_title or link_url}
            if link_description:
                article["description"] = link_description
            if image:
                article["thumbnail"] = image
            body["content"] = {"article": article}
            kind_of = "article"
        elif image:
            media: dict[str, Any] = {"id": image}
            if image_description:
                media["altText"] = image_description[:4086]
            body["content"] = {"media": media}
            kind_of = "image"
        answer, headers = await self._api.call("POST", "/rest/posts", body)
        urn = _header(headers, "X-RestLi-Id") or answer.get("id")
        if not urn:
            raise LinkedInError("LinkedIn took the post but did not say its id")
        return _json(
            {
                "post_urn": urn,
                "url": _post_link(urn),
                "posted_as": self._org,
                "visibility": "PUBLIC",
                "kind": kind_of,
            }
        )

    async def _page_image(self, data: bytes, kind: str) -> str:
        """Uploads an image owned by the page and gives its image URN."""
        answer, _ = await self._api.call(
            "POST",
            "/rest/images?action=initializeUpload",
            {"initializeUploadRequest": {"owner": self._org}},
        )
        value = answer.get("value") or {}
        url, image = value.get("uploadUrl"), value.get("image")
        if not url or not image:
            raise LinkedInError("LinkedIn did not say where to upload the image")
        await self._api.upload(url, data, kind)
        return image

    async def _me(self) -> str:
        if not self._person:
            await self.whoami()
        if not self._person:
            raise LinkedInError("LinkedIn did not say who is signed in")
        return self._person

    async def _upload(self, person: str, data: bytes, kind: str) -> str:
        """Registers an image with LinkedIn, uploads it, and gives its asset URN."""
        body = {
            "registerUploadRequest": {
                "recipes": ["urn:li:digitalmediaRecipe:feedshare-image"],
                "owner": person,
                "serviceRelationships": [
                    {"relationshipType": "OWNER", "identifier": "urn:li:userGeneratedContent"}
                ],
            }
        }
        answer, _ = await self._api.call(
            "POST", "/v2/assets", body, params={"action": "registerUpload"}
        )
        value = answer.get("value") or {}
        mechanism = (value.get("uploadMechanism") or {}).get(
            "com.linkedin.digitalmedia.uploading.MediaUploadHttpRequest"
        ) or {}
        url, asset = mechanism.get("uploadUrl"), value.get("asset")
        if not url or not asset:
            raise LinkedInError("LinkedIn did not say where to upload the image")
        await self._api.upload(url, data, kind)
        return asset


def _organization(value: Any) -> str | None:
    """The page's URN from the setting: its number, its URN or a link to it
    (`linkedin.com/company/121344032/…`). None when it is empty."""
    text = str(value or "").strip()
    if not text:
        return None
    found = re.search(r"(?:organization:|company/)?(\d{3,})", text)
    if not found:
        raise LinkedInError(
            "the setting organization_id is the page's number, as in "
            "linkedin.com/company/<number>/admin"
        )
    return f"urn:li:organization:{found.group(1)}"


def _little(text: str) -> str:
    """A page post's text in LinkedIn's "little text format": every reserved character
    escaped, except `#` before a word, which stays a hashtag."""
    out = []
    for i, char in enumerate(text):
        hashtag = (
            char == "#" and i + 1 < len(text) and (text[i + 1].isalnum() or text[i + 1] == "_")
        )
        if char in RESERVED and not hashtag:
            out.append("\\" + char)
        else:
            out.append(char)
    return "".join(out)


def _when(millis: Any) -> str | None:
    if not isinstance(millis, int | float):
        return None
    return datetime.fromtimestamp(millis / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _media(item: dict[str, Any], title: str | None, description: str | None) -> dict[str, Any]:
    item = {"status": "READY", **item}
    if title:
        item["title"] = {"text": title}
    if description:
        item["description"] = {"text": description}
    return item


def _header(headers: dict[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


TOOLS = ["whoami", "create_post", "delete_post"]
PAGE_TOOLS = ["list_posts", "list_comments", "create_comment"]
"""Only as a page: LinkedIn lets a member's app read nothing."""


def server(tools: Tools) -> MCPServer:
    mcp = MCPServer("linkedin")
    for name in TOOLS + (PAGE_TOOLS if tools.as_page else []):
        mcp.tool()(getattr(tools, name))
    return mcp


if __name__ == "__main__":
    if sys.argv[1:2]:
        raise SystemExit(f"unknown command {sys.argv[1]}")
    server(Tools(LinkedIn(os.environ.get("AIOS_ACCESS_TOKEN")))).run()
