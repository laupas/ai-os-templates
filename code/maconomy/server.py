"""Maconomy: Deltek Maconomy (ERP) through its RESTful API, as the signed-in user.

ai-os starts it in these ways:

- `server.py`: an MCP session over stdio, for a turn. AIOS_ACCESS_TOKEN is the
  user's Maconomy session (a reconnect token), sent as `Authorization: X-Reconnect`.
  The server keeps nothing.
- `server.py sign-in start|finish|refresh`, JSON on stdin: ai-os asks the server
  where to sign in, to log in with the Microsoft code, and to renew the session.
  ai-os keeps the token. Without a client secret Maconomy redeems the code itself
  (X-OIDC-Code) and the session is all there is: once Maconomy ends it, the user
  signs in again. With MACONOMY_CLIENT_SECRET the server redeems the code, logs in
  with the ID token (Bearer) and hands ai-os Microsoft's refresh token as well, so
  an ended session is opened again without the user.
- `server.py check`: whether the address and installation answer and offer
  Microsoft sign-in. Needs no sign-in.

Outside ai-os (Claude Code, Claude Desktop) it reads its settings from a JSON file
named by MACONOMY_SETTINGS, and its session from `local_login.py` (see README).

Codes, tokens and passwords are never printed, logged or put in an error.
"""

import base64
import contextlib
import json
import os
import re
import sys
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import aiohttp

try:
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # local_login.py and checklist.py need only aiohttp
    ToolError = Exception  # type: ignore[misc,assignment]

DEFAULTS: dict[str, Any] = {
    "base_url": "",
    "shortname": "",
    "api_version": "9.0",
    "containers": [],
    "all_containers": False,
    "hidden_containers": [],
    "max_rows": 200,
    "me_container": "api_currentemployee",
    "read_only": True,
    "writable": [],
    "session_minutes": 20,
}
AUTH_TYPE = "application/vnd.deltek.maconomy.authentication+json; charset=utf-8; version=3.0"
TIMEOUT = aiohttp.ClientTimeout(total=60)


def load_settings() -> dict[str, Any]:
    raw = os.environ.get("AIOS_CONNECTOR_SETTINGS")
    if raw is None and os.environ.get("MACONOMY_SETTINGS"):
        with open(os.environ["MACONOMY_SETTINGS"], encoding="utf-8") as f:
            raw = f.read()
    return DEFAULTS | json.loads(raw or "{}")


class MaconomyError(ToolError):
    """What Maconomy refused, in words an agent can pass on. A ToolError, or the MCP
    server keeps the words to itself and the agent sees only that the tool failed."""


class Maconomy:
    """Calls the Maconomy RESTful API of one installation."""

    def __init__(
        self,
        settings: dict[str, Any],
        token: str | None,
        on_renewed: Callable[[str], None] | None = None,
    ) -> None:
        self.base = str(settings["base_url"]).rstrip("/")
        self.shortname = str(settings["shortname"])
        self.containers_type = (
            "application/vnd.deltek.maconomy.containers+json; charset=utf-8; "
            f"version={settings['api_version']}"
        )
        self.token = token
        self._on_renewed = on_renewed
        """Told of a new session token Maconomy sends back (`Maconomy-Reconnect`).
        Only outside ai-os, which renews the session itself."""
        local = self.base.startswith(("http://127.0.0.1:", "http://localhost:"))
        if not (self.base.startswith("https://") or local):
            raise MaconomyError(
                "the connector's API address is not set (or not https): "
                "https://<company>maconomy.deltekenterprise.com/maconomy-api"
            )
        if not self.shortname:
            raise MaconomyError(
                "the connector's Installation is not set: the short name, as in "
                "<API address>/auth/<installation> (the web client's config.js has it)"
            )

    @property
    def auth_url(self) -> str:
        return f"{self.base}/auth/{quote(self.shortname, safe='')}"

    def containers_url(self, container: str) -> str:
        shortname, name = quote(self.shortname, safe=""), quote(container, safe="")
        return f"{self.base}/containers/{shortname}/{name}"

    async def auth_info(self) -> dict[str, Any]:
        """The installation's authentication resource; needs no sign-in."""
        status, _, data = await self._request("GET", self.auth_url, {"Accept": AUTH_TYPE})
        if status != 200 or not isinstance(data, dict):
            raise MaconomyError(f"{self.auth_url} answered {status}: {_message(data)}")
        return data.get("authentication") or {}

    async def login(self, authorization: str) -> str:
        """Logs in (`X-OIDC-Code ...` or `X-Reconnect ...`) and returns the session's
        reconnect token."""
        headers = {
            "Accept": AUTH_TYPE,
            "Authorization": authorization,
            "Maconomy-Authentication": "X-Reconnect",
        }
        status, response_headers, data = await self._request(
            "GET", f"{self.auth_url}/login", headers
        )
        token = response_headers.get("Maconomy-Reconnect")
        if status not in (200, 204) or not token:
            raise MaconomyError(f"Maconomy refused the sign-in ({status}): {_message(data)}")
        return token

    async def logout(self) -> int:
        headers = {
            "Accept": AUTH_TYPE,
            "Authorization": f"X-Reconnect {self.token}",
            "Maconomy-Authentication": "X-Log-Out",
        }
        status, _, _ = await self._request("GET", f"{self.auth_url}/login", headers)
        return status

    async def call(
        self, method: str, url: str, body: Any = None, extra: dict[str, str] | None = None
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """One containers call as the signed-in user: the JSON answer and headers."""
        if not self.token:
            raise MaconomyError("not signed in to Maconomy: sign in on the Connectors page")
        headers = {
            "Accept": self.containers_type,
            "Authorization": f"X-Reconnect {self.token}",
            **(extra or {}),
        }
        if body is not None:
            headers["Content-Type"] = self.containers_type
        status, response_headers, data = await self._request(method, url, headers, body)
        renewed = response_headers.get("Maconomy-Reconnect")
        if renewed and renewed != self.token:
            self.token = renewed
            if self._on_renewed is not None:
                self._on_renewed(renewed)
        if status == 401:
            raise MaconomyError(
                "the Maconomy session has ended (401): sign in again on the Connectors page"
            )
        if status >= 400:
            raise MaconomyError(f"Maconomy answered {status}: {_message(data)}")
        if isinstance(data, list):  # a bare list (of containers): kept, under a name
            data = {"containers": data}
        return (data if isinstance(data, dict) else {}), response_headers

    @staticmethod
    async def _request(
        method: str, url: str, headers: dict[str, str], body: Any = None
    ) -> tuple[int, dict[str, str], Any]:
        headers = {"Accept-Language": "en-US", **headers}
        data = json.dumps(body).encode() if body is not None else None
        try:
            async with (
                aiohttp.ClientSession(timeout=TIMEOUT) as session,
                session.request(method, url, data=data, headers=headers) as response,
            ):
                raw = await response.read()
                status, response_headers = response.status, dict(response.headers)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise MaconomyError(f"Maconomy could not be reached: {exc}") from exc
        text = raw.decode("utf-8", errors="replace")
        try:
            parsed: Any = json.loads(text) if text.strip() else None
        except json.JSONDecodeError:
            parsed = text[:300]
        return status, response_headers, parsed


def _message(data: Any) -> str:
    """Maconomy's own words for an error (`errorMessage`), or the start of the body."""
    if isinstance(data, dict):
        return str(data.get("errorMessage") or json.dumps(data)[:300])
    return str(data or "")[:300]


def _quoted(value: str) -> str:
    """A string literal in a Maconomy restriction."""
    return "'" + value.replace("'", "''") + "'"


def _compact(data: dict[str, Any]) -> dict[str, Any]:
    """A record without its empty fields: a card has hundreds."""
    return {k: v for k, v in data.items() if v not in ("", None)}


def _only(data: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    """The fields asked for and no others, whatever Maconomy sent along."""
    wanted = set(fields)
    return {k: v for k, v in data.items() if k in wanted}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _shape(value: Any, depth: int = 0) -> str:
    """The outline of a JSON answer (keys and types, a list's length and first
    item), short enough for an error, so a new answer format can be read from it."""
    if isinstance(value, dict):
        if depth > 3:
            return "{…}"
        items = list(value.items())
        inner = ", ".join(f"{k!r}: {_shape(v, depth + 1)}" for k, v in items[:8])
        return "{" + inner + (f", … {len(items) - 8} more keys" if len(items) > 8 else "") + "}"
    if isinstance(value, list):
        first = _shape(value[0], depth + 1) if value else ""
        return f"[{len(value)} × {first}]"
    if isinstance(value, str):
        return f"str({value[:40]!r}{'…' if len(value) > 40 else ''})"
    return type(value).__name__


NAME_LISTS = {"containers", "containernames", "names"}
"""Keys whose list holds container names as they are (Maconomy 23: `containerNames`)."""


def container_names(data: Any, shortname: str) -> dict[str, str]:
    """Container name to its title, from what `GET /containers/<installation>` answers.

    The answer is read loosely, since its shape differs between versions: any link
    to `/containers/<installation>/<name>…` (a template or a deeper path too), any
    key `container:<name>`, any object with a `containerName` or (inside a list) a
    `name`, a plain list of names (the whole answer, under `containerNames` or
    `containers`, or any list of nearly only names), and,
    when none of these is there, the answer's own keys that look like names and hold
    an object."""
    found: dict[str, str] = {}
    link = re.compile(
        r"/containers/" + re.escape(quote(shortname, safe="")) + r"/([A-Za-z0-9_]+)", re.I
    )
    rel = re.compile(r"^container:([A-Za-z0-9_]+)$", re.I)
    ident = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
    joined = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:[,;\s]+[A-Za-z][A-Za-z0-9_]*){2,}$")

    def title(item: Any) -> str:
        if not isinstance(item, dict):
            return ""
        return str(item.get("title") or item.get("label") or item.get("description") or "")

    def walk(value: Any, in_list: bool, names_here: bool, parent: Any = None) -> None:
        if isinstance(value, dict):
            name = value.get("containerName") or (value.get("name") if in_list else None)
            if isinstance(name, str) and name:
                found.setdefault(name, title(value))
            for key, child in value.items():
                matched = rel.match(str(key))
                if matched:
                    found.setdefault(matched.group(1), title(child))
                walk(child, False, str(key).lower() in NAME_LISTS, value)
        elif isinstance(value, list):
            strings = [c for c in value if isinstance(c, str)]
            names = sum(1 for c in strings if ident.match(c))
            plain = len(strings) >= 2 and names >= 0.9 * len(strings)
            for child in value:
                if isinstance(child, str):
                    if child and (names_here or plain):  # a plain list of names
                        found.setdefault(child, "")
                    else:
                        walk(child, True, False, parent)
                else:
                    walk(child, True, False, parent)
        elif isinstance(value, str):
            for matched in link.finditer(value):
                found.setdefault(matched.group(1), title(parent))
            if joined.match(value.strip()):  # names in one string, by commas or lines
                for name in re.split(r"[,;\s]+", value.strip()):
                    found.setdefault(name, "")

    walk(data, False, True)
    if not found and isinstance(data, dict):
        named = re.compile(r"^[a-z][a-z0-9_]*$")
        top = data.get("containers") if isinstance(data.get("containers"), dict) else data
        skip = {"meta", "links", "self", "href", "containers"}
        found = {
            k: title(v)
            for k, v in top.items()
            if named.match(k) and k not in skip and isinstance(v, dict)
        }
    return found


ME_FIELDS = [
    "employeenumber",
    "name1",
    "firstname",
    "lastname",
    "electronicmailaddress",
    "companynumber",
    "companyname1var",
    "departmentnumber",
]
"""What `maconomy_me` shows of the signed-in employee, as far as the container has it."""


class Tools:
    """The tools an agent sees. Every one reads; nothing is changed in Maconomy.

    One record is read the way Maconomy's web client does: an instance of the
    container is opened naming the fields wanted (it returns only those), the record
    is loaded into it with the instance's `Maconomy-Concurrency-Control` value, and
    the instance is closed again. Key fields come from the specification."""

    def __init__(self, maconomy: Maconomy, settings: dict[str, Any]) -> None:
        self._maconomy = maconomy
        self._containers = {c["name"]: c for c in settings["containers"] if c.get("name")}
        self._all = bool(settings.get("all_containers"))
        self._hidden = {str(n).lower() for n in settings.get("hidden_containers") or []}
        self._max_rows = int(settings["max_rows"])
        self._me = str(settings["me_container"])
        self._writable = set(settings.get("writable") or [])
        self._specs: dict[str, dict[str, dict[str, dict]]] = {}

    def _container(self, name: str) -> dict[str, Any]:
        """The settings of a container agents may read: a listed one, or with *Any
        container* on, every one Maconomy has that is not hidden (searched and listed
        by its key fields)."""
        if not name or name.lower() in self._hidden:
            raise MaconomyError(f"container {name!r} cannot be read with this connector")
        found = self._containers.get(name)
        if found is not None:
            return found
        if self._all:
            return {"name": name}
        allowed = ", ".join(sorted(self._containers)) or "none"
        raise MaconomyError(f"container {name!r} is not configured; these are: {allowed}")

    async def _spec(self, container: str) -> dict[str, dict[str, dict]]:
        """Pane name to field name to the field's description, from Maconomy."""
        if container not in self._specs:
            url = self._maconomy.containers_url(container) + "/specification"
            spec, _ = await self._maconomy.call("GET", url)
            panes = spec.get("panes") if isinstance(spec.get("panes"), dict) else {}
            self._specs[container] = {
                name: dict(pane.get("fields") or {})
                for name, pane in panes.items()
                if isinstance(pane, dict)
            }
        return self._specs[container]

    async def _keys(self, container: str) -> list[str]:
        spec = await self._spec(container)
        pane = spec.get("card") or spec.get("filter") or {}
        return [n for n, meta in pane.items() if isinstance(meta, dict) and meta.get("key")]

    async def _read(self, container: str, path: str, panes: dict[str, list[str]]) -> dict:
        """Loads one record (`;key=value…`, or `;any`) through a short-lived instance."""
        url = self._maconomy.containers_url(container)
        body = {"panes": {pane: {"fields": fields} for pane, fields in panes.items()}}
        instance, headers = await self._maconomy.call("POST", url + "/instances", body)
        instance_id = (instance.get("meta") or {}).get("containerInstanceId")
        if not instance_id:
            raise MaconomyError(f"Maconomy opened no instance of {container}")
        concurrency = headers.get("Maconomy-Concurrency-Control")
        try:
            data, _ = await self._maconomy.call(
                "POST",
                f"{url}/instances/{instance_id}/data{path}",
                {},
                {"Maconomy-Concurrency-Control": concurrency} if concurrency else None,
            )
        finally:
            with contextlib.suppress(MaconomyError):  # it times out on its own anyway
                await self._maconomy.call("DELETE", f"{url}/instances/{instance_id}")
        return data.get("panes") or {}

    async def maconomy_containers(self) -> str:
        """The usual Maconomy containers, with their key fields (which name one
        record), the fields a plain-text search looks in, and the fields a result
        list shows. Start here. When `more_with` says so, every other container
        Maconomy offers can be read too: find its name with that tool."""
        listed = [
            {
                "name": c["name"],
                "label": c.get("label") or c["name"],
                "keys": await self._keys(c["name"]),
                "search_fields": c.get("search_fields") or [],
                "list_fields": c.get("list_fields") or [],
            }
            for c in self._containers.values()
            if c["name"].lower() not in self._hidden
        ]
        if not self._all:
            return _json(listed)
        return _json({"containers": listed, "more_with": "maconomy_find_containers"})

    async def maconomy_find_containers(self, text: str | None = None) -> str:
        """Every container Maconomy offers you beyond the usual ones, by name (and
        title where Maconomy has one). `text` keeps those whose name or title has
        all its words (any part, any case), e.g. "opportunity" or "resource plan".
        Then learn a container's panes and fields with maconomy_describe; a search
        in it without `fields` shows its key fields."""
        if not self._all:
            raise MaconomyError("only the containers in maconomy_containers can be read")
        url = f"{self._maconomy.base}/containers/{quote(self._maconomy.shortname, safe='')}"
        data, _ = await self._maconomy.call("GET", url)
        names = container_names(data, self._maconomy.shortname)
        if not names:
            raise MaconomyError(
                "no container names found in Maconomy's answer; its shape: " + _shape(data)
            )
        words = (text or "").lower().split()
        found = [
            {"name": name, **({"title": title} if title else {})}
            for name, title in sorted(names.items())
            if name.lower() not in self._hidden
            and all(w in f"{name} {title}".lower() for w in words)
        ]
        return _json({"containers": found, "count": len(found), "of": len(names)})

    async def maconomy_describe(self, container: str, pane: str | None = None) -> str:
        """The panes of a container (card: the record, table: its lines, filter:
        the search list) and their fields: type, title, whether it is a key, is
        mandatory, or can be changed (`update`). Use it to learn real field names before you write a
        restriction or ask for fields; a pane has hundreds, so name the pane."""
        self._container(container)
        described = {}
        for name, fields in (await self._spec(container)).items():
            if pane and name != pane:
                continue
            described[name] = {
                field: {
                    k: v
                    for k, v in (meta if isinstance(meta, dict) else {}).items()
                    if k in ("type", "title", "key", "mandatory", "update", "enumType")
                    and v not in (None, False)
                }
                for field, meta in fields.items()
            }
        if pane and not described:
            raise MaconomyError(f"{container} has no pane {pane!r}")
        return _json(described)

    async def maconomy_search(
        self,
        container: str,
        text: str | None = None,
        restriction: str | None = None,
        fields: list[str] | None = None,
        order_by: list[str] | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> str:
        """Searches a container and returns matching rows.

        `text` looks for the words in the container's search fields (any part).
        `restriction` is Maconomy's own filter expression for anything precise,
        e.g. `jobnumber = '10042'`, `jobname like '*Digital Office*'` (`*` is any
        text), `periodstart >= date(2026,11,1)`; combine with `and`, `or`,
        brackets. Both together must hold. `fields` defaults to the container's
        list fields; `order_by` names fields, `-` in front for descending. When
        there may be more, the answer has `next_offset` to pass back as `offset`."""
        config = self._container(container)
        parts = []
        if text:
            searched = config.get("search_fields") or await self._keys(container)
            if not searched:
                raise MaconomyError(f"{container} has no search fields; use a restriction")
            pattern = _quoted(f"*{text.strip()}*")
            parts.append("(" + " or ".join(f"{f} like {pattern}" for f in searched) + ")")
        if restriction:
            parts.append(f"({restriction})")
        size = max(1, min(limit or self._max_rows, self._max_rows))
        body: dict[str, Any] = {
            "fields": fields or config.get("list_fields") or await self._keys(container),
            "limit": size,
            "offset": max(0, offset),
        }
        if parts:
            body["restriction"] = " and ".join(parts)
        if order_by:
            body["orderBy"] = [
                {"field": f.lstrip("-"), **({"ascending": False} if f.startswith("-") else {})}
                for f in order_by
            ]
        url = self._maconomy.containers_url(container) + "/filter"
        data, _ = await self._maconomy.call("POST", url, body)
        records = ((data.get("panes") or {}).get("filter") or {}).get("records") or []
        rows = [_compact(r.get("data") or {}) for r in records]
        answer: dict[str, Any] = {"rows": rows, "count": len(rows)}
        if len(rows) == size:
            answer["next_offset"] = max(0, offset) + size
        return _json(answer)

    async def maconomy_get(
        self,
        container: str,
        key: dict[str, str] | str,
        panes: list[str] | None = None,
        fields: list[str] | None = None,
    ) -> str:
        """One record, by its key: a value when the container has one key field,
        else an object of all key fields (see maconomy_containers). `panes`
        defaults to ["card"]; add "table" for its lines (a timesheet's or expense
        sheet's rows). `fields` limits the card to those fields; without it you get
        every field that has a value."""
        self._container(container)
        names = await self._keys(container)
        values = key if isinstance(key, dict) else dict(zip(names[:1], [key], strict=False))
        missing = [n for n in names if n not in values]
        if not values or missing:
            raise MaconomyError(f"{container} is named by {', '.join(names)}; missing: {missing}")
        spec = await self._spec(container)
        wanted = panes or ["card"]
        unknown = [p for p in wanted if p not in spec]
        if unknown:
            raise MaconomyError(f"{container} has no pane {unknown[0]!r}; it has {sorted(spec)}")
        asked = {p: list(fields or spec[p]) if p == "card" else list(spec[p]) for p in wanted}
        path = "".join(f";{quote(k, safe='')}={quote(str(v), safe='')}" for k, v in values.items())
        found = await self._read(container, path, asked)
        answer: dict[str, Any] = {}
        for pane in wanted:
            records = (found.get(pane) or {}).get("records") or []
            rows = [_only(_compact(r.get("data") or {}), asked[pane]) for r in records]
            if pane == "card":
                answer[pane] = rows[0] if rows else None
            else:
                answer[pane] = rows[: self._max_rows]
                if len(rows) > self._max_rows:
                    answer[f"{pane}_cut_off_at"] = self._max_rows
        return _json(answer)

    async def maconomy_me(self) -> str:
        """Who is signed in to Maconomy: employee number, name, email, company,
        department. Use the employee number for "my" timesheets, expense sheets or
        jobs."""
        card = (await self._spec(self._me)).get("card") or {}
        fields = [f for f in ME_FIELDS if f in card] or list(card)[:20]
        found = await self._read(self._me, ";any", {"card": fields})
        rows = (found.get("card") or {}).get("records") or []
        return _json(_only(_compact(rows[0].get("data") or {}), fields) if rows else None)

    async def maconomy_update(
        self,
        container: str,
        key: dict[str, str] | str,
        changes: dict[str, Any],
        expected: dict[str, Any],
    ) -> str:
        """Changes fields on one record's card. A human approves every change first.

        `key` names the record as in maconomy_get. `changes` maps each field to its
        new value; `expected` maps the same fields to the values you read just
        before (with maconomy_get): the human sees old and new, and nothing is
        written if a value is no longer what you read. Only fields Maconomy lets
        change can be changed (maconomy_describe: the card's fields). Answers the
        fields as Maconomy has them afterwards."""
        if container not in self._writable:
            allowed = ", ".join(sorted(self._writable)) or "none"
            raise MaconomyError(f"{container} cannot be changed here; these can: {allowed}")
        self._container(container)
        problem = update_problem(changes, expected)
        if problem:
            raise MaconomyError(problem)
        card = (await self._spec(container)).get("card") or {}
        unknown = [f for f in changes if f not in card]
        if unknown:
            raise MaconomyError(f"{container} has no card field {', '.join(unknown)}")
        fixed = [f for f in changes if not (card[f] or {}).get("update")]
        if fixed:
            raise MaconomyError(f"Maconomy does not let these change: {', '.join(fixed)}")
        names = await self._keys(container)
        values = key if isinstance(key, dict) else dict(zip(names[:1], [key], strict=False))
        if not values or any(n not in values for n in names):
            raise MaconomyError(f"{container} is named by {', '.join(names)}")
        path = "".join(f";{quote(k, safe='')}={quote(str(v), safe='')}" for k, v in values.items())
        fields = list(dict.fromkeys([*names, *changes]))
        url = self._maconomy.containers_url(container)
        instance, headers = await self._maconomy.call(
            "POST", url + "/instances", {"panes": {"card": {"fields": fields}}}
        )
        instance_id = (instance.get("meta") or {}).get("containerInstanceId")
        if not instance_id:
            raise MaconomyError(f"Maconomy opened no instance of {container}")
        try:
            loaded, headers = await self._maconomy.call(
                "POST",
                f"{url}/instances/{instance_id}/data{path}",
                {},
                {"Maconomy-Concurrency-Control": headers.get("Maconomy-Concurrency-Control", "")},
            )
            records = ((loaded.get("panes") or {}).get("card") or {}).get("records") or []
            if not records:
                raise MaconomyError(f"no {container} record {values}")
            current = records[0].get("data") or {}
            moved = {f: current.get(f) for f in changes if not _same(current.get(f), expected[f])}
            if moved:
                raise MaconomyError(
                    f"not changed: the record no longer has what you read; now {_json(moved)}"
                )
            updated, _ = await self._maconomy.call(
                "POST",
                f"{url}/instances/{instance_id}/data/panes/card/0",
                {"data": changes},
                {"Maconomy-Concurrency-Control": headers.get("Maconomy-Concurrency-Control", "")},
            )
        finally:
            with contextlib.suppress(MaconomyError):
                await self._maconomy.call("DELETE", f"{url}/instances/{instance_id}")
        after = ((updated.get("panes") or {}).get("card") or {}).get("records") or [{}]
        data = after[0].get("data") or {}
        return _json({"changed": {f: data.get(f) for f in changes}, "record": values})


def _same(current: Any, expected: Any) -> bool:
    """Whether a field still has the value read before: as text, since an agent
    may write `3` for `3.0` or a number as a string."""
    if current in ("", None) and expected in ("", None):
        return True
    try:
        return float(current) == float(expected)
    except (TypeError, ValueError):
        return str(current).strip() == str(expected).strip()


def update_problem(changes: Any, expected: Any) -> str | None:
    """What is wrong with an update's arguments, before anything is asked or read."""
    if not isinstance(changes, dict) or not changes:
        return "nothing to change: give `changes` as field: new value"
    if not isinstance(expected, dict):
        return "give `expected`: the value each field has now (read it first)"
    missing = [f for f in changes if f not in expected]
    if missing:
        return f"read these first and give their values in `expected`: {', '.join(missing)}"
    return None


def preflight(tool: str, arguments: dict[str, Any], settings: dict[str, Any]) -> dict[str, str]:
    """Asked before a human is: refuse what cannot go through, word the rest as
    old and new values. Runs without a sign-in, so it reads nothing in Maconomy;
    the tool checks the old values before it writes."""
    if tool != "maconomy_update":
        return {"ask": f"Run {tool}?"}
    container = arguments.get("container")
    if settings.get("read_only") or container not in set(settings.get("writable") or []):
        return {"deny": f"{container} cannot be changed with this connector"}
    problem = update_problem(arguments.get("changes"), arguments.get("expected"))
    if problem:
        return {"deny": problem}
    key = arguments.get("key")
    named = ", ".join(f"{k} {v}" for k, v in key.items()) if isinstance(key, dict) else str(key)
    lines = [
        f"- {field}: {_shown(arguments['expected'][field])} -> {_shown(value)}"
        for field, value in arguments["changes"].items()
    ]
    return {"ask": f"Change {container} {named} in Maconomy?\n" + "\n".join(lines)}


def _shown(value: Any) -> str:
    return "(empty)" if value in ("", None) else json.dumps(value, ensure_ascii=False)


TOOLS = [
    "maconomy_me",
    "maconomy_containers",
    "maconomy_describe",
    "maconomy_search",
    "maconomy_get",
]
FINDING = ["maconomy_find_containers"]
"""Offered only with *Any container* on."""
WRITING = ["maconomy_update"]


def server(tools: Tools, settings: dict[str, Any]) -> Any:
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer("maconomy")
    finding = FINDING if settings.get("all_containers") else []
    for name in TOOLS + finding + ([] if settings["read_only"] else WRITING):
        mcp.tool()(getattr(tools, name))
    return mcp


# ---- sign-in, asked by ai-os ------------------------------------------------


def oidc_authorization(redirect_uri: str, code: str) -> str:
    """Maconomy's X-OIDC-Code: base64 of `<redirect_uri>:code`."""
    grant = f"<{redirect_uri}>:{code}".encode()
    return "X-OIDC-Code " + base64.b64encode(grant).decode("ascii")


SECRET_VARIABLE = "MACONOMY_CLIENT_SECRET"
"""A client secret of Maconomy's own Entra app, for ai-os. With it, the connector
redeems the Microsoft code itself and keeps Microsoft's refresh token, so a
session Maconomy ends (it does, about once a day) is opened again with a fresh ID
token (`Authorization: Bearer`), without the user."""


def client_secret() -> str | None:
    """The client secret, if set: ai-os leaves an unset variable as `${NAME}`."""
    value = os.environ.get(SECRET_VARIABLE, "").strip()
    return value if value and not value.startswith("${") else None


class Entra:
    """Microsoft's token endpoint for Maconomy's own app, as Maconomy publishes it
    in `GET /auth/<installation>`. Errors carry Microsoft's reason, never a token."""

    def __init__(self, provider: dict[str, Any], secret: str) -> None:
        self._endpoint = str(provider.get("tokenEndpoint") or "")
        self._client_id = str(provider["clientID"])
        self._secret = secret
        if not self._endpoint.startswith("https://"):
            raise MaconomyError("Maconomy publishes no Microsoft token endpoint")

    @classmethod
    async def of(cls, maconomy: Maconomy, secret: str) -> "Entra":
        providers = (await maconomy.auth_info()).get("openIDProviders") or []
        if not providers:
            raise MaconomyError("this installation offers no OpenID (Microsoft) sign-in")
        return cls(providers[0], secret)

    async def redeem(self, code: str, redirect_uri: str) -> tuple[list[str], str | None]:
        """(tokens to log in with, refresh token) for a sign-in code."""
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}
        return await self._token(form)

    async def renew(self, refresh_token: str) -> tuple[list[str], str | None]:
        """(tokens to log in with, refresh token, maybe a new one) for a refresh token."""
        return await self._token({"grant_type": "refresh_token", "refresh_token": refresh_token})

    async def _token(self, form: dict[str, str]) -> tuple[list[str], str | None]:
        """The ID token and then the access token, as far as Microsoft sent them:
        Maconomy takes the ID token, and v1 leaves it out of some renewals."""
        form = {**form, "client_id": self._client_id, "client_secret": self._secret}
        if "/v2.0/" in self._endpoint:
            form["scope"] = "openid offline_access"
        else:  # v1, which Maconomy publishes: tokens for the app itself
            form["resource"] = self._client_id
            form["scope"] = "openid"
        try:
            async with (
                aiohttp.ClientSession(timeout=TIMEOUT) as session,
                session.post(self._endpoint, data=form) as response,
            ):
                status = response.status
                data = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise MaconomyError(f"Microsoft could not be reached: {exc}") from exc
        if not isinstance(data, dict):
            data = {}
        tokens = [str(data[k]) for k in ("id_token", "access_token") if data.get(k)]
        if status != 200 or not tokens:
            reason = str(data.get("error_description") or "no token").splitlines()[0]
            raise MaconomyError(f"Microsoft refused ({data.get('error', status)}): {reason[:200]}")
        return tokens, data.get("refresh_token")


async def bearer_login(maconomy: Maconomy, tokens: list[str]) -> str:
    """A Maconomy session for the first of Microsoft's tokens Maconomy takes."""
    refused: MaconomyError | None = None
    for token in tokens:
        try:
            return await maconomy.login(f"Bearer {token}")
        except MaconomyError as exc:
            refused = exc
    assert refused is not None  # Entra hands out at least one token
    raise refused


def _held(refresh_token: str) -> dict[str, str | None]:
    """What ai-os keeps as the refresh token: the Maconomy session alone, or with a
    secret also Microsoft's refresh token, as JSON."""
    if refresh_token.startswith("{"):
        with contextlib.suppress(ValueError):
            held = json.loads(refresh_token)
            if isinstance(held, dict) and held.get("session"):
                return {"session": str(held["session"]), "entra": held.get("entra")}
    return {"session": refresh_token, "entra": None}


def _signed(session: str, entra: str | None, lifetime: int) -> dict[str, Any]:
    kept = json.dumps({"session": session, "entra": entra}) if entra else session
    return {"access_token": session, "refresh_token": kept, "expires_in": lifetime}


async def sign_in(
    step: str, asked: dict[str, Any], settings: dict[str, Any], secret: str | None = None
) -> dict[str, Any]:
    maconomy = Maconomy(settings, None)
    lifetime = int(settings["session_minutes"]) * 60
    if step == "start":
        info = await maconomy.auth_info()
        providers = info.get("openIDProviders") or []
        if "x-oidc-code" not in (info.get("schemes") or {}) or not providers:
            raise MaconomyError("this installation offers no OpenID (Microsoft) sign-in")
        provider = providers[0]
        return {
            "authorization_endpoint": provider["authorizationEndpoint"],
            "client_id": provider["clientID"],
            "scopes": ["openid"],
            "params": {"response_mode": "query"},
            "pkce": False,  # whoever redeems the code sends no verifier
        }
    if step == "finish":
        entra_token = None
        if secret:  # redeemed here, so Microsoft's refresh token stays with ai-os
            entra = await Entra.of(maconomy, secret)
            tokens, entra_token = await entra.redeem(asked["code"], asked["redirect_uri"])
            token = await bearer_login(maconomy, tokens)
        else:  # Maconomy redeems it: the session is all there is
            token = await maconomy.login(oidc_authorization(asked["redirect_uri"], asked["code"]))
        signed = _signed(token, entra_token, lifetime)
        account = await signed_in_account(settings, token)
        return {**signed, "account": account} if account else signed
    if step == "refresh":
        held = _held(asked["refresh_token"])
        try:
            token = await maconomy.login(f"X-Reconnect {held['session']}")
        except MaconomyError as ended:
            if not (held["entra"] and secret):
                raise
            # Maconomy ended the session: a fresh ID token opens a new one.
            tokens, renewed = await (await Entra.of(maconomy, secret)).renew(held["entra"])
            token = await bearer_login(maconomy, tokens)
            held["entra"] = renewed or held["entra"]
            note = f"Maconomy had ended the session ({ended}); opened a new one with Microsoft"
            return {**_signed(token, held["entra"], lifetime), "note": note}
        return _signed(token, held["entra"], lifetime)
    raise MaconomyError(f"unknown sign-in step {step}")


async def signed_in_account(settings: dict[str, Any], token: str) -> dict[str, Any] | None:
    """Who signed in, for the console: name, employee number, email, company. A
    sign-in does not fail when this cannot be read."""
    try:
        me = json.loads(await Tools(Maconomy(settings, token), settings).maconomy_me())
    except (MaconomyError, ValueError, KeyError):
        return None
    if not isinstance(me, dict):
        return None
    full = " ".join(str(me[k]) for k in ("firstname", "lastname") if me.get(k))
    name = str(me.get("name1") or full or me.get("employeenumber") or "")
    if not name:
        return None
    labels = {
        "employeenumber": "Employee",
        "electronicmailaddress": "Email",
        "companyname1var": "Company",
        "departmentnumber": "Department",
    }
    details = {label: str(me[field]) for field, label in labels.items() if me.get(field)}
    return {"name": name, "details": details}


async def check(settings: dict[str, Any]) -> dict[str, Any]:
    try:
        info = await Maconomy(settings, None).auth_info()
    except MaconomyError as exc:
        return {"ok": False, "detail": str(exc)}
    schemes = sorted((info.get("schemes") or {}).keys())
    if "x-oidc-code" not in schemes or not info.get("openIDProviders"):
        return {"ok": False, "detail": f"no Microsoft sign-in offered; schemes: {schemes}"}
    names = ", ".join(c.get("name", "?") for c in settings["containers"]) or "none"
    if settings.get("all_containers"):
        hidden = ", ".join(settings.get("hidden_containers") or []) or "none"
        names = f"{names} and any other (hidden: {hidden})"
    detail = f"Maconomy answers and offers Microsoft sign-in; containers: {names}"
    if client_secret():
        detail += "; sessions Maconomy ends are opened again with Microsoft (client secret set)"
    else:
        detail += "; no client secret: users sign in again whenever Maconomy ends a session"
    return {"ok": True, "detail": detail}


def main() -> None:
    import asyncio

    settings = load_settings()
    command = sys.argv[1:2]
    if command == ["sign-in"]:
        try:
            asked = json.loads(sys.stdin.read() or "{}")
            answer = asyncio.run(sign_in(sys.argv[2], asked, settings, client_secret()))
        except MaconomyError as exc:
            raise SystemExit(str(exc)) from None
        print(json.dumps(answer))
    elif command == ["check"]:
        print(json.dumps(asyncio.run(check(settings))))
    elif command == ["preflight"]:
        print(json.dumps(preflight(sys.argv[2], json.loads(sys.argv[3]), settings)))
    elif command:
        raise SystemExit(f"unknown command {sys.argv[1]}")
    else:
        token = os.environ.get("AIOS_ACCESS_TOKEN")
        if token is None and "AIOS_CONNECTOR_SETTINGS" not in os.environ:
            import local_login

            store = local_login.TokenStore(settings)
            maconomy = Maconomy(settings, store.get(), on_renewed=store.put)
        else:
            maconomy = Maconomy(settings, token)
        server(Tools(maconomy, settings), settings).run()


if __name__ == "__main__":
    main()
