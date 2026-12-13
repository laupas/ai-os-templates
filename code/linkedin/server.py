"""LinkedIn: posts on the signed-in member's own profile, through LinkedIn's
self-serve "Share on LinkedIn" product (the `w_member_social` permission).

ai-os starts it as an MCP session over stdio, for a turn. AIOS_ACCESS_TOKEN is the
access token of the turn's sign-in (the connector's `oauth:` client, each user's own
LinkedIn account). LinkedIn gives self-serve apps no refresh token: an access token
lives 60 days, then the user signs in again. The server keeps nothing: no token, no
data.

LinkedIn lets these apps write, not read: there is no API here for the feed, the
member's own posts, messages or other people's profiles.
"""

import ipaddress
import json
import os
import re
import socket
import sys
from typing import Any, Literal
from urllib.parse import quote, urljoin, urlsplit

import aiohttp
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from yarl import URL

DEFAULTS = {"default_visibility": "PUBLIC"}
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


class LinkedInError(ToolError):
    """What LinkedIn refused, in words an agent can pass on. A ToolError, or the MCP
    server keeps the words to itself and the agent sees only that the tool failed."""


class LinkedIn:
    """Calls LinkedIn's API as the signed-in member."""

    def __init__(self, token: str | None, base: str = API) -> None:
        self._token = token
        self._base = base.rstrip("/")

    async def call(
        self, method: str, path: str, body: Any = None, params: dict[str, str] | None = None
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
    """The tools. Each runs as the signed-in member."""

    def __init__(self, api: LinkedIn) -> None:
        self._api = api
        self._person: str | None = None

    async def whoami(self) -> str:
        """The signed-in LinkedIn member: name, email, and the URN posts are made under."""
        me, _ = await self._api.call("GET", "/v2/userinfo")
        self._person = f"urn:li:person:{me.get('sub')}" if me.get("sub") else None
        return _json(
            {
                "name": me.get("name"),
                "email": me.get("email"),
                "person_urn": self._person,
                "picture": me.get("picture"),
                "locale": me.get("locale"),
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
        """Publishes a post on the signed-in member's own LinkedIn profile, as them.

        `text` is the post itself (at most 3000 characters, plain text; line breaks,
        emoji, #hashtags work). `visibility`: PUBLIC (anyone) or CONNECTIONS (first-degree
        connections only); left out, the connector's default. With `link_url` it shares
        an article or page as a link card (`link_title`, `link_description` optional).
        With `image_url` (a public https JPEG, PNG or GIF, at most 8 MB) it posts that
        image instead. Not both. The member approves the post before it goes out.
        """
        text = (text or "").strip()
        if not text:
            raise LinkedInError("a post needs text")
        if len(text) > MAX_TEXT:
            raise LinkedInError(f"LinkedIn takes at most {MAX_TEXT} characters, not {len(text)}")
        if link_url and image_url:
            raise LinkedInError("a post carries a link or an image, not both")
        shown = visibility or SETTINGS["default_visibility"]
        if shown not in ("PUBLIC", "CONNECTIONS"):
            raise LinkedInError("visibility is PUBLIC or CONNECTIONS")
        person = await self._me()
        content: dict[str, Any] = {"shareCommentary": {"text": text}, "shareMediaCategory": "NONE"}
        if link_url:
            if urlsplit(link_url).scheme not in ("http", "https"):
                raise LinkedInError("a link starts with https:// or http://")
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
        """Deletes one of the signed-in member's own posts, by its URN or its link, as
        create_post gave them. The member approves it first."""
        urn = _post_urn(post)
        await self._api.call("DELETE", "/v2/ugcPosts/" + quote(urn, safe=""))
        return _json({"deleted": urn})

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


def server(tools: Tools) -> MCPServer:
    mcp = MCPServer("linkedin")
    for name in TOOLS:
        mcp.tool()(getattr(tools, name))
    return mcp


if __name__ == "__main__":
    if sys.argv[1:2]:
        raise SystemExit(f"unknown command {sys.argv[1]}")
    server(Tools(LinkedIn(os.environ.get("AIOS_ACCESS_TOKEN")))).run()
