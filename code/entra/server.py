"""Entra: users, groups, roles, sign-ins and app registrations of the Microsoft Entra
tenant, through Microsoft Graph, as the signed-in user.

ai-os starts it as an MCP session over stdio, for a turn. AIOS_ACCESS_TOKEN is the
access token of the turn's sign-in (the connector's `oauth:` client, each user's own
account). The permissions are delegated: Graph lets a call through only when the
app may make it *and* the user's own Entra role allows it, so a user without an
admin role reads what any member may read and changes nothing. The server keeps
nothing: no token, no data.
"""

import asyncio
import json
import os
import re
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import aiohttp
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

DEFAULTS = {"read_only": False, "max_results": 25, "max_listed": 1000}
SETTINGS = DEFAULTS | json.loads(os.environ.get("AIOS_CONNECTOR_SETTINGS") or "{}")
# Only the tests set this: ai-os passes a code connector nothing it does not declare.
GRAPH = os.environ.get("ENTRA_GRAPH_URL") or "https://graph.microsoft.com/v1.0"
TIMEOUT = aiohttp.ClientTimeout(total=60)
PAGE = 100
"""Items Graph is asked for per page of a collection; it follows the next page."""
GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

USER_FIELDS = (
    "id,displayName,userPrincipalName,mail,jobTitle,department,officeLocation,"
    "companyName,employeeId,mobilePhone,businessPhones,usageLocation,accountEnabled,"
    "userType,createdDateTime,lastPasswordChangeDateTime,onPremisesSyncEnabled"
)
GROUP_FIELDS = (
    "id,displayName,description,mail,mailNickname,mailEnabled,securityEnabled,"
    "groupTypes,visibility,membershipRule,createdDateTime,onPremisesSyncEnabled"
)
APP_FIELDS = (
    "id,appId,displayName,signInAudience,createdDateTime,passwordCredentials,"
    "keyCredentials,web,publisherDomain,notes"
)
DELETED_FIELDS = "id,displayName,userPrincipalName,mail,deletedDateTime"
PASSWORD_SETS = (
    "ABCDEFGHJKLMNPQRSTUVWXYZ",
    "abcdefghijkmnopqrstuvwxyz",
    "23456789",
    "!#$%*+-=?@_",
)
"""What a temporary password is drawn from: no look-alikes (0/O, 1/l/I), and
symbols that survive being pasted into a chat or a mail."""
CHANGEABLE = {
    "display_name": "displayName",
    "given_name": "givenName",
    "surname": "surname",
    "job_title": "jobTitle",
    "department": "department",
    "office_location": "officeLocation",
    "company_name": "companyName",
    "employee_id": "employeeId",
    "mobile_phone": "mobilePhone",
    "usage_location": "usageLocation",
    "account_enabled": "accountEnabled",
}
"""What update_user may change, by the name the tool takes."""


class GraphError(ToolError):
    """What Graph refused, in words an agent can pass on. A ToolError, or the MCP
    server keeps the words to itself and the agent sees only that the tool failed."""


class Graph:
    """Calls Microsoft Graph as the signed-in user."""

    def __init__(self, token: str | None, base: str = GRAPH, token_file: str | None = None) -> None:
        self._started_with = token
        self._token_file = token_file
        self._base = base.rstrip("/")

    async def call(
        self,
        method: str,
        path: str,
        params: dict[str, str] | None = None,
        body: Any = None,
        search: bool = False,
    ) -> dict[str, Any]:
        """One Graph call. `search` adds `ConsistencyLevel: eventual`, which Graph wants
        for `$search` and `$count` on users and groups."""
        if not self._token:
            raise GraphError("not signed in to Microsoft: sign in on the Connectors page")
        headers = {"Authorization": f"Bearer {self._token}"}
        if search:
            headers["ConsistencyLevel"] = "eventual"
        async with (
            aiohttp.ClientSession(timeout=TIMEOUT) as session,
            session.request(
                method, self._base + path, params=params, json=body, headers=headers
            ) as response,
        ):
            return self._answer(response.status, await response.read())

    async def collect(
        self,
        path: str,
        params: dict[str, str],
        most: int,
        search: bool = False,
        sized: bool = True,
    ) -> tuple[list[dict[str, Any]], bool, int | None]:
        """Up to `most` items of a collection, page after page (`@odata.nextLink`),
        whether items are left beyond them, and how many there are in all when Graph
        says (`@odata.count`, asked for with `$count`). `sized` asks for pages of PAGE
        items; not every collection takes `$top`."""
        items: list[dict[str, Any]] = []
        sizes = {"$top": str(min(most, PAGE))} if sized else {}
        data = await self.call("GET", path, {**params, **sizes}, None, search)
        total = data.get("@odata.count")
        total = total if isinstance(total, int) else None
        while True:
            items += data.get("value", [])
            link = data.get("@odata.nextLink")
            if not link or len(items) >= most:
                return items[:most], bool(link) or len(items) > most, total
            data = await self.call("GET", self._within(link), None, None, search)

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

    def _within(self, link: str) -> str:
        """A next-page link as a path under the Graph address. The token goes to Graph
        and nowhere else, so a link to another host is refused."""
        if not link.startswith(self._base + "/"):
            raise GraphError("Graph gave a next-page link to another address; stopped")
        return link[len(self._base) :]

    @staticmethod
    def _answer(status: int, raw: bytes) -> dict[str, Any]:
        data = json.loads(raw) if raw.strip() else {}
        if status == 401:
            raise GraphError("Microsoft refused the sign-in (401): sign in again")
        if status >= 400:
            error = data.get("error", {}) if isinstance(data, dict) else {}
            message = error.get("message") or raw.decode(errors="replace")[:300]
            if status == 403:
                message += (
                    " (403: the signed-in user's Entra role, or the app's permissions, "
                    "do not allow this)"
                )
            raise GraphError(f"Graph answered {status}: {message}")
        return data if isinstance(data, dict) else {}


def _id(value: str) -> str:
    return quote(value.strip(), safe="@.")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _wanted(limit: int | None) -> int:
    """How many results a search or log gives: `max_results` unless asked for more, and
    never more than `max_listed`."""
    most = int(SETTINGS["max_listed"])
    return max(1, min(limit or int(SETTINGS["max_results"]), most))


def _listed(limit: int | None) -> int:
    most = int(SETTINGS["max_listed"])
    return max(1, min(limit or most, most))


def _listing(key: str, rows: list[dict], more: bool, total: int | None = None) -> str:
    """Rows of a collection, whether that is all of them, and how many there are in
    all when Graph said."""
    if not more:
        return _json({key: rows, "complete": True})
    most = int(SETTINGS["max_listed"])
    of = f" of {total}" if total is not None else ""
    if len(rows) < most:
        hint = f"Ask again with a higher limit (at most {most}) or narrow it down."
    else:
        hint = f"That is the most one call gives ({most}): narrow it down."
    answer: dict[str, Any] = {key: rows, "complete": False}
    if total is not None:
        answer["total"] = total
    answer["note"] = f"only the first {len(rows)}{of}: there are more. {hint}"
    return _json(answer)


def _temporary_password(length: int = 16) -> str:
    """A random password with at least one of each kind (Entra wants three of
    four), from the operating system's random source."""
    every = "".join(PASSWORD_SETS)
    chars = [secrets.choice(kind) for kind in PASSWORD_SETS]
    chars += [secrets.choice(every) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _nickname(text: str) -> str:
    """A mail nickname: the letters, digits and . _ - of the text, at most 64."""
    return re.sub(r"[^A-Za-z0-9._-]", "", text)[:64]


def _quoted(value: str) -> str:
    """A value inside a quoted OData string."""
    return value.replace("'", "''")


def _words(query: str) -> str:
    """A `$search` value: each property searched for the words, quoted for Graph."""
    clean = query.replace('"', "").strip()
    if not clean:
        raise GraphError("say what to look for")
    return clean


def _since(days: int) -> str:
    start = datetime.now(UTC) - timedelta(days=max(1, min(days, 30)))
    return start.strftime("%Y-%m-%dT%H:%M:%SZ")


def _user_row(u: dict) -> dict:
    return {
        "user_id": u.get("id"),
        "name": u.get("displayName"),
        "upn": u.get("userPrincipalName"),
        "mail": u.get("mail"),
        "job_title": u.get("jobTitle"),
        "department": u.get("department"),
        "enabled": u.get("accountEnabled"),
        "type": u.get("userType"),
    }


def _group_row(g: dict) -> dict:
    kinds = g.get("groupTypes") or []
    if "Unified" in kinds:
        kind = "microsoft365"
    elif g.get("securityEnabled") and g.get("mailEnabled"):
        kind = "mail-enabled security"
    elif g.get("securityEnabled"):
        kind = "security"
    else:
        kind = "distribution"
    return {
        "group_id": g.get("id"),
        "name": g.get("displayName"),
        "kind": kind,
        "dynamic": "DynamicMembership" in kinds,
        "mail": g.get("mail"),
        "description": g.get("description"),
        "synced_from_on_premises": bool(g.get("onPremisesSyncEnabled")),
    }


def _deleted_row(u: dict) -> dict:
    deleted = u.get("deletedDateTime")
    left = None
    if deleted:
        gone = datetime.fromisoformat(deleted) + timedelta(days=30)
        left = max(0, (gone - datetime.now(UTC)).days)
    return {
        "user_id": u.get("id"),
        "name": u.get("displayName"),
        "upn": u.get("userPrincipalName"),
        "mail": u.get("mail"),
        "deleted": (deleted or "")[:16] or None,
        "days_left": left,
    }


def _matches(u: dict, query: str | None) -> bool:
    """Whether a user's name, address or user principal name contain the words. A
    deleted user's user principal name starts with its id, so containing is enough."""
    if not query or not query.strip():
        return True
    words = query.strip().lower()
    return any(
        words in (u.get(f) or "").lower() for f in ("displayName", "userPrincipalName", "mail")
    )


def _member_row(m: dict) -> dict:
    kind = (m.get("@odata.type") or "").removeprefix("#microsoft.graph.")
    return {
        "id": m.get("id"),
        "kind": kind or None,
        "name": m.get("displayName"),
        "upn_or_mail": m.get("userPrincipalName") or m.get("mail"),
    }


def _secrets(app: dict) -> list[dict]:
    """An app's client secrets and certificates, with when each runs out."""
    now = datetime.now(UTC)
    rows = []
    for kind, field in (("secret", "passwordCredentials"), ("certificate", "keyCredentials")):
        for c in app.get(field) or []:
            end = c.get("endDateTime")
            left = None
            if end:
                ends = datetime.fromisoformat(end)
                left = (ends - now).days
            rows.append(
                {
                    "kind": kind,
                    "name": c.get("displayName"),
                    "expires": (end or "")[:10] or None,
                    "days_left": left,
                }
            )
    return sorted(rows, key=lambda r: r["days_left"] if r["days_left"] is not None else 10**6)


class Entra:
    """The tools. Each runs with the signed-in user's own Entra rights."""

    def __init__(self, graph: Graph) -> None:
        self._graph = graph

    # Reading

    async def whoami(self) -> str:
        """The signed-in account, and the Entra roles it holds now (a role that must be
        activated in PIM first is not among them)."""
        me = await self._graph.call(
            "GET", "/me", {"$select": "id,displayName,userPrincipalName,mail"}
        )
        roles, _, _ = await self._graph.collect(
            "/me/memberOf/microsoft.graph.directoryRole", {"$select": "displayName"}, 200
        )
        return _json(
            {
                "user_id": me.get("id"),
                "name": me.get("displayName"),
                "upn": me.get("userPrincipalName"),
                "roles": sorted(r.get("displayName") for r in roles if r.get("displayName")),
            }
        )

    async def find_users(self, query: str, limit: int | None = None) -> str:
        """Users whose name, mail or user principal name contain the words (start of a
        word, as Entra searches). Guests too. `complete` says whether that is all of
        them; `list_users` lists users without words."""
        words = _words(query)
        items, more, total = await self._graph.collect(
            "/users",
            {
                "$search": f'"displayName:{words}" OR "mail:{words}" OR '
                f'"userPrincipalName:{words}"',
                "$select": USER_FIELDS,
                "$count": "true",
            },
            _wanted(limit),
            search=True,
        )
        return _listing("users", [_user_row(u) for u in items], more, total)

    async def list_users(
        self,
        department: str | None = None,
        job_title: str | None = None,
        enabled: bool | None = None,
        guests: bool | None = None,
        limit: int | None = None,
    ) -> str:
        """Every user of the tenant, by name, or only those that match all the given
        filters: `department` and `job_title` (exact, any case), `enabled` (false: sign-in
        blocked), `guests` (true: only guests, false: only members). `complete` says
        whether that is all of them, `total` how many match in all."""
        where = []
        if department:
            where.append(f"department eq '{_quoted(department.strip())}'")
        if job_title:
            where.append(f"jobTitle eq '{_quoted(job_title.strip())}'")
        if enabled is not None:
            where.append(f"accountEnabled eq {str(enabled).lower()}")
        if guests is not None:
            where.append(f"userType eq '{'Guest' if guests else 'Member'}'")
        params = {"$select": USER_FIELDS, "$count": "true", "$orderby": "displayName"}
        if where:
            params["$filter"] = " and ".join(where)
        items, more, total = await self._graph.collect(
            "/users", params, _listed(limit), search=True
        )
        return _listing("users", [_user_row(u) for u in items], more, total)

    async def get_user(self, user: str) -> str:
        """A user by id, user principal name or mail address: profile, state and
        manager."""
        u = await self._user(user, USER_FIELDS)
        try:
            boss = await self._graph.call(
                "GET",
                f"/users/{_id(u['id'])}/manager",
                {"$select": "id,displayName,userPrincipalName"},
            )
        except GraphError:  # 404 when the user has none
            boss = {}
        return _json(
            {
                **_user_row(u),
                "office": u.get("officeLocation"),
                "company": u.get("companyName"),
                "employee_id": u.get("employeeId"),
                "mobile_phone": u.get("mobilePhone"),
                "business_phones": u.get("businessPhones") or [],
                "usage_location": u.get("usageLocation"),
                "created": (u.get("createdDateTime") or "")[:10] or None,
                "password_changed": (u.get("lastPasswordChangeDateTime") or "")[:10] or None,
                "synced_from_on_premises": bool(u.get("onPremisesSyncEnabled")),
                "manager": (
                    {"user_id": boss.get("id"), "name": boss.get("displayName")}
                    if boss.get("id")
                    else None
                ),
            }
        )

    async def user_memberships(self, user: str, indirect: bool = False) -> str:
        """The groups and Entra roles a user is in. `indirect` also gives the groups
        and roles reached through another group."""
        u = await self._user(user, "id")
        kind = "transitiveMemberOf" if indirect else "memberOf"
        items, more, _ = await self._graph.collect(
            f"/users/{_id(u['id'])}/{kind}", {}, _listed(None)
        )
        rows = []
        for i in items:
            kind_of = (i.get("@odata.type") or "").removeprefix("#microsoft.graph.")
            if kind_of == "group":
                rows.append({**_group_row(i), "type": "group"})
            elif kind_of == "directoryRole":
                rows.append({"type": "role", "name": i.get("displayName"), "id": i.get("id")})
            else:
                rows.append({"type": kind_of or None, "name": i.get("displayName")})
        return _listing("memberships", rows, more)

    async def user_sign_ins(self, user: str, days: int = 7, limit: int | None = None) -> str:
        """A user's sign-ins over the last days (1 to 30), newest first: when, which
        app, from where, and whether it worked. Needs Entra ID P1 and a role that may
        read sign-in logs."""
        u = await self._user(user, "id")
        items, more, _ = await self._graph.collect(
            "/auditLogs/signIns",
            {"$filter": f"userId eq '{u['id']}' and createdDateTime ge {_since(days)}"},
            _wanted(limit),
        )
        rows = []
        for s in items:
            status = s.get("status") or {}
            place = s.get("location") or {}
            rows.append(
                {
                    "when": (s.get("createdDateTime") or "")[:16] or None,
                    "app": s.get("appDisplayName"),
                    "ip": s.get("ipAddress"),
                    "place": ", ".join(
                        p for p in (place.get("city"), place.get("countryOrRegion")) if p
                    )
                    or None,
                    "ok": status.get("errorCode") == 0,
                    "failure": status.get("failureReason") if status.get("errorCode") else None,
                    "conditional_access": s.get("conditionalAccessStatus"),
                    "client": s.get("clientAppUsed"),
                }
            )
        return _listing("sign_ins", rows, more)

    async def user_auth_methods(self, user: str) -> str:
        """How a user can sign in: the registered methods (authenticator app, phone,
        FIDO2 key, Windows Hello, password, …). Which, not the secrets."""
        u = await self._user(user, "id")
        data = await self._graph.call("GET", f"/users/{_id(u['id'])}/authentication/methods")
        rows = []
        for m in data.get("value", []):
            kind = (m.get("@odata.type") or "").removeprefix("#microsoft.graph.")
            rows.append(
                {
                    "method": kind.removesuffix("AuthenticationMethod") or None,
                    "detail": m.get("displayName") or m.get("phoneNumber") or m.get("model"),
                    "added": (m.get("createdDateTime") or "")[:10] or None,
                }
            )
        return _json(rows)

    async def find_groups(self, query: str, limit: int | None = None) -> str:
        """Groups whose name, mail or description contain the words. `complete` says
        whether that is all of them; `list_groups` lists groups without words."""
        words = _words(query)
        items, more, total = await self._graph.collect(
            "/groups",
            {
                "$search": f'"displayName:{words}" OR "mail:{words}" OR "description:{words}"',
                "$select": GROUP_FIELDS,
                "$count": "true",
            },
            _wanted(limit),
            search=True,
        )
        return _listing("groups", [_group_row(g) for g in items], more, total)

    async def list_groups(
        self,
        kind: Literal["microsoft365", "security", "mail-enabled security", "distribution"]
        | None = None,
        dynamic: bool | None = None,
        limit: int | None = None,
    ) -> str:
        """Every group of the tenant, by name, or only those of one `kind` and with
        (`dynamic` true) or without (false) dynamic membership. `complete` says whether
        that is all of them, `total` how many match in all."""
        unified = "groupTypes/any(c:c eq 'Unified')"
        where = {
            None: [],
            "microsoft365": [unified],
            "security": ["securityEnabled eq true", "mailEnabled eq false", f"not {unified}"],
            "mail-enabled security": [
                "securityEnabled eq true",
                "mailEnabled eq true",
                f"not {unified}",
            ],
            "distribution": ["securityEnabled eq false", "mailEnabled eq true", f"not {unified}"],
        }[kind]
        if dynamic is not None:
            rule = "groupTypes/any(c:c eq 'DynamicMembership')"
            where.append(rule if dynamic else f"not {rule}")
        params = {"$select": GROUP_FIELDS, "$count": "true", "$orderby": "displayName"}
        if where:
            params["$filter"] = " and ".join(where)
        items, more, total = await self._graph.collect(
            "/groups", params, _listed(limit), search=True
        )
        return _listing("groups", [_group_row(g) for g in items], more, total)

    async def get_group(self, group: str) -> str:
        """A group by id or exact name: kind, mail, description, owners and how many
        members it has."""
        g = await self._group(group)
        owners, more, _ = await self._graph.collect(f"/groups/{_id(g['id'])}/owners", {}, 100)
        count = await self._count(f"/groups/{_id(g['id'])}/members")
        return _json(
            {
                **_group_row(g),
                "visibility": g.get("visibility"),
                "membership_rule": g.get("membershipRule"),
                "created": (g.get("createdDateTime") or "")[:10] or None,
                "owners": [_member_row(o) for o in owners],
                "owners_complete": not more,
                "members": count,
            }
        )

    async def group_members(
        self, group: str, indirect: bool = False, limit: int | None = None
    ) -> str:
        """Every member of a group (users, groups, devices, service principals).
        `indirect` also gives the members of groups inside it. `complete` says whether
        that is all of them."""
        g = await self._group(group)
        kind = "transitiveMembers" if indirect else "members"
        items, more, _ = await self._graph.collect(
            f"/groups/{_id(g['id'])}/{kind}",
            {"$select": "id,displayName,userPrincipalName,mail"},
            _listed(limit),
        )
        return _listing("members", [_member_row(m) for m in items], more)

    async def list_role_holders(self, role: str | None = None) -> str:
        """Who holds which Entra role now (Global Administrator, User Administrator,
        …); with `role`, only roles whose name contains it. Roles nobody holds are left
        out. Eligible PIM assignments that are not activated are not shown. A role
        with `complete` false has more holders than shown."""
        roles, _, _ = await self._graph.collect(
            "/directoryRoles", {"$select": "id,displayName"}, 500, sized=False
        )
        wanted = [
            r
            for r in roles
            if r.get("id") and (not role or role.lower() in (r.get("displayName") or "").lower())
        ]
        # Each role's members on their own: `$expand=members` gives only the first 20.
        holders = await asyncio.gather(
            *(
                self._graph.collect(
                    f"/directoryRoles/{_id(r['id'])}/members",
                    {"$select": "id,displayName,userPrincipalName,mail"},
                    _listed(None),
                )
                for r in wanted
            )
        )
        rows = []
        for r, (members, more, _) in zip(wanted, holders, strict=True):
            if members:
                row = {"role": r.get("displayName"), "holders": [_member_row(m) for m in members]}
                if more:
                    row["complete"] = False
                rows.append(row)
        return _json(sorted(rows, key=lambda r: r["role"] or ""))

    async def find_apps(self, query: str | None = None, limit: int | None = None) -> str:
        """App registrations whose name contains the words (all, without words), each
        with its client secrets and certificates and the days left until they run
        out."""
        params = {"$select": APP_FIELDS}
        search = False
        if query and query.strip():
            params["$search"] = f'"displayName:{_words(query)}"'
            search = True
        items, more, _ = await self._graph.collect(
            "/applications", params, _listed(limit) if not search else _wanted(limit), search
        )
        rows = [
            {
                "app_object_id": a.get("id"),
                "client_id": a.get("appId"),
                "name": a.get("displayName"),
                "audience": a.get("signInAudience"),
                "created": (a.get("createdDateTime") or "")[:10] or None,
                "redirect_uris": ((a.get("web") or {}).get("redirectUris")) or [],
                "credentials": _secrets(a),
            }
            for a in items
        ]
        return _listing("apps", rows, more)

    async def audit_log(
        self, days: int = 7, user: str | None = None, limit: int | None = None
    ) -> str:
        """Changes made in the directory over the last days (1 to 30), newest first:
        who changed what. With `user`, only the changes that user made."""
        where = f"activityDateTime ge {_since(days)}"
        if user:
            u = await self._user(user, "id")
            where += f" and initiatedBy/user/id eq '{u['id']}'"
        items, more, _ = await self._graph.collect(
            "/auditLogs/directoryAudits", {"$filter": where}, _wanted(limit)
        )
        rows = []
        for a in items:
            by = a.get("initiatedBy") or {}
            who = (by.get("user") or {}).get("userPrincipalName") or (by.get("app") or {}).get(
                "displayName"
            )
            rows.append(
                {
                    "when": (a.get("activityDateTime") or "")[:16] or None,
                    "activity": a.get("activityDisplayName"),
                    "by": who,
                    "targets": [
                        t.get("userPrincipalName") or t.get("displayName")
                        for t in a.get("targetResources") or []
                    ],
                    "result": a.get("result"),
                }
            )
        return _listing("changes", rows, more)

    async def list_deleted_users(self, query: str | None = None) -> str:
        """Users deleted in the last 30 days, which `restore_user` can bring back,
        newest first; with `query`, only those whose name, address or user principal
        name contain it."""
        items, more, _ = await self._graph.collect(
            "/directory/deletedItems/microsoft.graph.user",
            {"$select": DELETED_FIELDS},
            _listed(None),
        )
        rows = [_deleted_row(u) for u in items if _matches(u, query)]
        rows.sort(key=lambda r: r["deleted"] or "", reverse=True)
        return _listing("deleted_users", rows, more)

    # Writing (each approved by a human; Graph also checks the user's role)

    async def create_user(
        self,
        display_name: str,
        user_principal_name: str,
        mail_nickname: str | None = None,
        given_name: str | None = None,
        surname: str | None = None,
        job_title: str | None = None,
        department: str | None = None,
        usage_location: str | None = None,
        account_enabled: bool = True,
    ) -> str:
        """Creates a user in the cloud with a random temporary password, which they
        must change at their first sign-in. The answer holds that password once: hand
        it to the person on a safe way. `usage_location` (two letters, e.g. CH) is
        needed before a licence can be assigned. Licences, groups and the manager are
        set afterwards."""
        upn = user_principal_name.strip()
        if "@" not in upn or upn.startswith("@") or " " in upn:
            raise GraphError("give the user principal name as name@domain of the tenant")
        nickname = _nickname(mail_nickname or upn.split("@")[0])
        if not nickname:
            raise GraphError("give a mail_nickname: the name has no letters to make one")
        password = _temporary_password()
        body: dict[str, Any] = {
            "accountEnabled": account_enabled,
            "displayName": display_name.strip(),
            "userPrincipalName": upn,
            "mailNickname": nickname,
            "passwordProfile": {"password": password, "forceChangePasswordNextSignIn": True},
        }
        given = {
            "given_name": given_name,
            "surname": surname,
            "job_title": job_title,
            "department": department,
            "usage_location": usage_location,
        }
        body |= {CHANGEABLE[k]: v.strip() for k, v in given.items() if v and v.strip()}
        u = await self._graph.call("POST", "/users", body=body)
        return _json(
            {
                "created": _user_row(u),
                "temporary_password": password,
                "must_change_at_first_sign_in": True,
            }
        )

    async def delete_user(self, user: str) -> str:
        """Deletes a user. They stay in the deleted users for 30 days, from where
        `restore_user` brings them back with their groups and licences; after that
        they are gone. A user synced from on-premises is deleted there instead."""
        u = await self._user(user, "id,displayName,userPrincipalName,onPremisesSyncEnabled")
        if u.get("onPremisesSyncEnabled"):
            raise GraphError(
                f"{u.get('displayName')} is synced from on-premises Active Directory: "
                "delete them there"
            )
        if u.get("id") == await self._me():
            raise GraphError("that is the signed-in user: nobody deletes themselves here")
        await self._graph.call("DELETE", f"/users/{_id(u['id'])}")
        return _json(
            {
                "deleted": u.get("displayName"),
                "upn": u.get("userPrincipalName"),
                "user_id": u.get("id"),
                "restorable_for_days": 30,
            }
        )

    async def restore_user(self, user: str) -> str:
        """Brings a deleted user back (within 30 days), with their groups and
        licences: by id, or by a name or address that only one deleted user has (see
        `list_deleted_users`)."""
        user = user.strip()
        if not user:
            raise GraphError("say which user")
        if GUID.match(user):
            target = user
        else:
            items, _, _ = await self._graph.collect(
                "/directory/deletedItems/microsoft.graph.user",
                {"$select": DELETED_FIELDS},
                _listed(None),
            )
            found = [u for u in items if _matches(u, user)]
            if not found:
                raise GraphError(f"no deleted user matches {user}: try list_deleted_users")
            if len(found) > 1:
                ids = ", ".join(f"{u.get('displayName')} ({u['id']})" for u in found)
                raise GraphError(f"{len(found)} deleted users match {user}; give the id: {ids}")
            target = found[0]["id"]
        u = await self._graph.call("POST", f"/directory/deletedItems/{_id(target)}/restore")
        return _json({"restored": _user_row(u)})

    async def reset_password(self, user: str) -> str:
        """Gives a user a new random temporary password, which they must change at
        their next sign-in. The answer holds that password once: hand it to the person
        on a safe way. Sessions stay signed in; add `revoke_sessions` for a
        compromised account. Not for users synced from on-premises, nor for yourself
        (change your own in My Account)."""
        u = await self._user(user, "id,displayName,userPrincipalName,onPremisesSyncEnabled")
        if u.get("onPremisesSyncEnabled"):
            raise GraphError(
                f"{u.get('displayName')} is synced from on-premises Active Directory: "
                "reset the password there"
            )
        if u.get("id") == await self._me():
            raise GraphError(
                "that is the signed-in user: change your own password in My Account "
                "(https://myaccount.microsoft.com)"
            )
        password = _temporary_password()
        await self._graph.call(
            "PATCH",
            f"/users/{_id(u['id'])}",
            body={"passwordProfile": {"password": password, "forceChangePasswordNextSignIn": True}},
        )
        return _json(
            {
                "user": u.get("displayName"),
                "upn": u.get("userPrincipalName"),
                "temporary_password": password,
                "must_change_at_next_sign_in": True,
            }
        )

    async def update_user(
        self,
        user: str,
        display_name: str | None = None,
        given_name: str | None = None,
        surname: str | None = None,
        job_title: str | None = None,
        department: str | None = None,
        office_location: str | None = None,
        company_name: str | None = None,
        employee_id: str | None = None,
        mobile_phone: str | None = None,
        usage_location: str | None = None,
        account_enabled: bool | None = None,
    ) -> str:
        """Changes a user's profile fields; only those given. `account_enabled` false
        blocks sign-in (true allows it again). An empty text clears a field."""
        given = {
            "display_name": display_name,
            "given_name": given_name,
            "surname": surname,
            "job_title": job_title,
            "department": department,
            "office_location": office_location,
            "company_name": company_name,
            "employee_id": employee_id,
            "mobile_phone": mobile_phone,
            "usage_location": usage_location,
            "account_enabled": account_enabled,
        }
        body = {CHANGEABLE[k]: (None if v == "" else v) for k, v in given.items() if v is not None}
        if not body:
            raise GraphError("say which fields to change")
        u = await self._user(user, "id,displayName")
        await self._graph.call("PATCH", f"/users/{_id(u['id'])}", body=body)
        return _json({"changed": u.get("displayName"), "fields": sorted(body)})

    async def set_manager(self, user: str, manager: str | None = None) -> str:
        """Sets a user's manager (another user), or removes it without `manager`."""
        u = await self._user(user, "id,displayName")
        if manager:
            m = await self._user(manager, "id,displayName")
            await self._graph.call(
                "PUT",
                f"/users/{_id(u['id'])}/manager/$ref",
                body={"@odata.id": f"{GRAPH}/users/{m['id']}"},
            )
            return _json({"user": u.get("displayName"), "manager": m.get("displayName")})
        await self._graph.call("DELETE", f"/users/{_id(u['id'])}/manager/$ref")
        return _json({"user": u.get("displayName"), "manager": None})

    async def revoke_sessions(self, user: str) -> str:
        """Signs a user out everywhere: every refresh token and session cookie stops
        working, so each app asks for a new sign-in (within about an hour)."""
        u = await self._user(user, "id,displayName")
        await self._graph.call("POST", f"/users/{_id(u['id'])}/revokeSignInSessions")
        return _json({"signed_out": u.get("displayName")})

    async def create_group(
        self,
        name: str,
        kind: Literal["security", "microsoft365"] = "security",
        description: str | None = None,
        mail_nickname: str | None = None,
        owners: list[str] | None = None,
        members: list[str] | None = None,
    ) -> str:
        """Creates a group with assigned membership: a security group, or a Microsoft
        365 group (with a mailbox, Teams-ready, private). Owners and members are users
        by id, user principal name or mail address."""
        nickname = mail_nickname or re.sub(r"[^A-Za-z0-9._-]", "", name.replace(" ", "-"))
        if not nickname:
            raise GraphError("give a mail_nickname: the name has no letters to make one")
        body: dict[str, Any] = {
            "displayName": name,
            "mailNickname": nickname[:64],
            "securityEnabled": kind == "security",
            "mailEnabled": kind == "microsoft365",
            "groupTypes": ["Unified"] if kind == "microsoft365" else [],
        }
        if kind == "microsoft365":
            body["visibility"] = "Private"
        if description:
            body["description"] = description
        for field, users in (("owners@odata.bind", owners), ("members@odata.bind", members)):
            if users:
                ids = [(await self._user(x, "id"))["id"] for x in users]
                body[field] = [f"{GRAPH}/users/{i}" for i in ids]
        g = await self._graph.call("POST", "/groups", body=body)
        return _json(_group_row(g))

    async def update_group(
        self, group: str, name: str | None = None, description: str | None = None
    ) -> str:
        """Changes a group's name or description."""
        body = {
            k: v for k, v in (("displayName", name), ("description", description)) if v is not None
        }
        if not body:
            raise GraphError("say what to change")
        g = await self._group(group)
        await self._graph.call("PATCH", f"/groups/{_id(g['id'])}", body=body)
        return _json({"changed": g.get("displayName"), "fields": sorted(body)})

    async def delete_group(self, group: str) -> str:
        """Deletes a group. A Microsoft 365 group can be restored for 30 days (in the
        Entra admin center); a security group cannot."""
        g = await self._group(group)
        await self._graph.call("DELETE", f"/groups/{_id(g['id'])}")
        return _json({"deleted": g.get("displayName"), "kind": _group_row(g)["kind"]})

    async def add_group_member(self, group: str, member: str, as_owner: bool = False) -> str:
        """Adds a user to a group, or as one of its owners with `as_owner`."""
        g = await self._group(group)
        u = await self._user(member, "id,displayName")
        link = "owners" if as_owner else "members"
        await self._graph.call(
            "POST",
            f"/groups/{_id(g['id'])}/{link}/$ref",
            body={"@odata.id": f"{GRAPH}/directoryObjects/{u['id']}"},
        )
        return _json({"group": g.get("displayName"), "added": u.get("displayName"), "as": link})

    async def remove_group_member(self, group: str, member: str, as_owner: bool = False) -> str:
        """Removes a user from a group, or from its owners with `as_owner`."""
        g = await self._group(group)
        u = await self._user(member, "id,displayName")
        link = "owners" if as_owner else "members"
        await self._graph.call("DELETE", f"/groups/{_id(g['id'])}/{link}/{_id(u['id'])}/$ref")
        return _json({"group": g.get("displayName"), "removed": u.get("displayName"), "from": link})

    # Lookups

    async def _me(self) -> str | None:
        me = await self._graph.call("GET", "/me", {"$select": "id"})
        return me.get("id")

    async def _user(self, user: str, fields: str) -> dict[str, Any]:
        """A user by id or user principal name; a mail address that is not one is
        looked up by its mail."""
        user = user.strip()
        if not user:
            raise GraphError("say which user")
        try:
            return await self._graph.call("GET", f"/users/{_id(user)}", {"$select": fields})
        except GraphError as error:
            if "@" not in user or "404" not in str(error):
                raise
        found = await self._graph.call(
            "GET",
            "/users",
            {"$filter": f"mail eq '{user.replace(chr(39), chr(39) * 2)}'", "$select": fields},
        )
        users = found.get("value", [])
        if len(users) != 1:
            raise GraphError(f"no single user with the address {user}: try find_users")
        return users[0]

    async def _group(self, group: str) -> dict[str, Any]:
        """A group by id, or by its exact name or mail nickname."""
        group = group.strip()
        if not group:
            raise GraphError("say which group")
        if GUID.match(group):
            return await self._graph.call("GET", f"/groups/{_id(group)}", {"$select": GROUP_FIELDS})
        quoted = group.replace("'", "''")
        found = await self._graph.call(
            "GET",
            "/groups",
            {
                "$filter": f"displayName eq '{quoted}' or mailNickname eq '{quoted}'",
                "$select": GROUP_FIELDS,
            },
        )
        groups = found.get("value", [])
        if not groups:
            raise GraphError(f"no group named {group}: try find_groups")
        if len(groups) > 1:
            ids = ", ".join(g["id"] for g in groups)
            raise GraphError(f"{len(groups)} groups are named {group}; give the id: {ids}")
        return groups[0]

    async def _count(self, path: str) -> int | None:
        """How many items a collection holds (`@odata.count`); None when Graph will not
        say."""
        try:
            data = await self._graph.call(
                "GET", path, {"$count": "true", "$top": "1", "$select": "id"}, search=True
            )
        except GraphError:
            return None
        count = data.get("@odata.count")
        return count if isinstance(count, int) else None


READING = [
    "whoami",
    "find_users",
    "list_users",
    "get_user",
    "user_memberships",
    "user_sign_ins",
    "user_auth_methods",
    "find_groups",
    "list_groups",
    "get_group",
    "group_members",
    "list_role_holders",
    "find_apps",
    "audit_log",
    "list_deleted_users",
]
WRITING = [
    "create_user",
    "delete_user",
    "restore_user",
    "reset_password",
    "update_user",
    "set_manager",
    "revoke_sessions",
    "create_group",
    "update_group",
    "delete_group",
    "add_group_member",
    "remove_group_member",
]


def server(entra: Entra) -> MCPServer:
    mcp = MCPServer("entra")
    for name in READING + ([] if SETTINGS["read_only"] else WRITING):
        mcp.tool()(getattr(entra, name))
    return mcp


if __name__ == "__main__":
    if sys.argv[1:2]:
        raise SystemExit(f"unknown command {sys.argv[1]}")
    server(
        Entra(
            Graph(
                os.environ.get("AIOS_ACCESS_TOKEN"),
                token_file=os.environ.get("AIOS_ACCESS_TOKEN_FILE"),
            )
        )
    ).run()
