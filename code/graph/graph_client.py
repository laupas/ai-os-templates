import asyncio
import json
from typing import Any

import aiohttp
from graph_error import GraphError
from graph_path import GraphPath
from graph_response import GraphResponse
from token_source import TokenSource
from yarl import URL

ROOT = "https://graph.microsoft.com"
TIMEOUT = aiohttp.ClientTimeout(total=90)
WAITS = 2
"""How often a throttled or briefly unavailable call is tried again."""
LONGEST_WAIT = 20
"""Seconds Graph may ask to wait before a retry; longer, and the agent is told instead."""
RETRIED = {429, 503, 504}
TEXTUAL = ("text/", "application/json", "application/xml", "application/xhtml")


class GraphClient:
    """Calls Microsoft Graph as the signed-in user. It sends the token to Graph's root
    and nowhere else."""

    def __init__(self, tokens: TokenSource, root: str = ROOT) -> None:
        self._tokens = tokens
        self._root = root.rstrip("/")

    @property
    def root(self) -> str:
        return self._root

    async def send(
        self, method: str, where: GraphPath, body: Any = None, eventual: bool = False
    ) -> GraphResponse:
        return await self._send(method, where.address, where.query, body, eventual)

    async def collect(
        self, first: dict[str, Any], most: int, eventual: bool
    ) -> tuple[list[Any], bool]:
        """Up to `most` items of a collection whose first page is `first`, page after page
        (`@odata.nextLink`), and whether items are left beyond them."""
        items = list(first.get("value") or [])
        link = first.get("@odata.nextLink")
        while link and len(items) < most:
            page = await self._send("GET", self._within(str(link)), {}, None, eventual)
            data = page.data if isinstance(page.data, dict) else {}
            items += data.get("value") or []
            link = data.get("@odata.nextLink")
        return items[:most], bool(link) or len(items) > most

    async def _send(
        self,
        method: str,
        address: str,
        query: dict[str, str],
        body: Any,
        eventual: bool,
    ) -> GraphResponse:
        token = self._tokens.current()
        if not token:
            raise GraphError("not signed in to Microsoft: sign in on the Connectors page")
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if eventual:
            headers["ConsistencyLevel"] = "eventual"
        url = URL(self._root + address)
        for attempt in range(WAITS + 1):
            async with (
                aiohttp.ClientSession(timeout=TIMEOUT) as session,
                session.request(
                    method,
                    url,
                    params=query or None,
                    json=body if body is not None else None,
                    headers=headers,
                ) as response,
            ):
                raw = await response.read()
                if response.status in RETRIED and attempt < WAITS:
                    wait = _retry_after(response.headers)
                    if wait is not None and wait <= LONGEST_WAIT:
                        await asyncio.sleep(wait)
                        continue
                return self._answer(response, raw)
        raise GraphError("Graph kept throttling the calls (429): try again in a minute")

    def _within(self, link: str) -> str:
        """A next-page link as a path under Graph's root. A link to another host is
        refused, since the token would go with it."""
        if not link.startswith(self._root + "/"):
            raise GraphError("Graph gave a next-page link to another address; stopped")
        return link[len(self._root) :]

    @staticmethod
    def _answer(response: aiohttp.ClientResponse, raw: bytes) -> GraphResponse:
        status = response.status
        kind = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
        data: Any = None
        if raw.strip() and "json" in kind:
            try:
                data = json.loads(raw)
            except ValueError:
                data = None
        if status == 401:
            raise GraphError(
                "Microsoft refused the sign-in (401): sign in again on the Connectors page"
            )
        if status >= 400:
            raise GraphError(_refusal(status, data, raw))
        text = None
        if data is None and raw and kind.startswith(TEXTUAL):
            text = raw.decode(errors="replace")
        return GraphResponse(
            status=status,
            content_type=kind,
            size=len(raw),
            data=data,
            text=text,
            location=response.headers.get("Location"),
        )


def _refusal(status: int, data: Any, raw: bytes) -> str:
    error = data.get("error") if isinstance(data, dict) else None
    error = error if isinstance(error, dict) else {}
    message = error.get("message") or raw.decode(errors="replace")[:300] or "no details"
    code = error.get("code")
    if code:
        message = f"{code}: {message}"
    if status == 403:
        message += (
            " (403: the signed-in user's own rights, or the Graph permissions consented "
            "for the app, do not allow this; whoami lists what the token carries)"
        )
    if status == 429:
        message += " (429: Graph throttles these calls; try again in a minute)"
    return f"Graph answered {status}: {message}"


def _retry_after(headers: Any) -> float | None:
    value = headers.get("Retry-After")
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None
