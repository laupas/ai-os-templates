"""Azure: subscriptions, resource groups, resources, costs, the activity log, metrics,
role assignments and Advisor recommendations of Microsoft Azure, through Azure
Resource Manager, as the signed-in user.

ai-os starts it as an MCP session over stdio, for a turn. AIOS_ACCESS_TOKEN is the
access token of the turn's sign-in (the connector's `oauth:` client, each user's own
account, for `https://management.azure.com/user_impersonation`). Azure lets a call
through only when the user's own Azure role assignments (RBAC) allow it, so a Reader
reads and changes nothing. The server keeps nothing: no token, no data.
"""

import asyncio
import base64
import json
import os
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import aiohttp
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

DEFAULTS = {"read_only": False, "max_results": 25, "max_listed": 1000}
SETTINGS = DEFAULTS | json.loads(os.environ.get("AIOS_CONNECTOR_SETTINGS") or "{}")
# Only the tests set this: ai-os passes a code connector nothing it does not declare.
ARM = os.environ.get("AZURE_ARM_URL") or "https://management.azure.com"
TIMEOUT = aiohttp.ClientTimeout(total=90)
PAGE = 100
"""Items Azure is asked for per page of a collection where it takes `$top`."""
WAITS = 2
"""How often a throttled call (429) is tried again, when Azure says to wait briefly."""
LONGEST_WAIT = 20
GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
RESOURCE_ID = re.compile(r"^/subscriptions/[0-9a-fA-F-]{36}(/[^/?#\s]+)*$")

V_SUBSCRIPTIONS = "2022-12-01"
V_RESOURCES = "2021-04-01"
V_GRAPH = "2022-10-01"
V_COSTS = "2023-11-01"
V_ACTIVITY = "2015-04-01"
V_METRICS = "2018-01-01"
V_AUTHORIZATION = "2022-04-01"
V_ADVISOR = "2023-01-01"
V_COMPUTE = "2024-07-01"
V_WEB = "2023-12-01"

GROUPINGS = {
    "resource_group": "ResourceGroupName",
    "service": "ServiceName",
    "resource": "ResourceId",
    "location": "ResourceLocation",
    "meter": "MeterCategory",
}
"""What costs are grouped by, by the name the tool takes."""
POWER = {
    "microsoft.compute/virtualmachines": {
        "start": "start",
        "stop": "powerOff",
        "deallocate": "deallocate",
        "restart": "restart",
    },
    "microsoft.web/sites": {"start": "start", "stop": "stop", "restart": "restart"},
}
"""What set_power_state may do, by resource type: the action Azure takes for each."""
POWER_VERSIONS = {"microsoft.compute/virtualmachines": V_COMPUTE, "microsoft.web/sites": V_WEB}


class AzureError(ToolError):
    """What Azure refused, in words an agent can pass on. A ToolError, or the MCP
    server keeps the words to itself and the agent sees only that the tool failed."""


class Arm:
    """Calls Azure Resource Manager as the signed-in user."""

    def __init__(self, token: str | None, base: str = ARM, token_file: str | None = None) -> None:
        self._started_with = token
        self._token_file = token_file
        self._base = base.rstrip("/")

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

    @property
    def token(self) -> str | None:
        return self._token

    async def call(
        self,
        method: str,
        path: str,
        version: str | None,
        params: dict[str, str] | None = None,
        body: Any = None,
    ) -> dict[str, Any]:
        """One call. `version` is the `api-version`; None for a next-page link, which
        carries its own."""
        if not self._token:
            raise AzureError("not signed in to Azure: sign in on the Connectors page")
        query = dict(params or {})
        if version:
            query["api-version"] = version
        headers = {"Authorization": f"Bearer {self._token}"}
        for attempt in range(WAITS + 1):
            async with (
                aiohttp.ClientSession(timeout=TIMEOUT) as session,
                session.request(
                    method, self._base + path, params=query, json=body, headers=headers
                ) as response,
            ):
                raw = await response.read()
                if response.status == 429 and attempt < WAITS:
                    wait = _retry_after(response.headers)
                    if wait is not None and wait <= LONGEST_WAIT:
                        await asyncio.sleep(wait)
                        continue
                return self._answer(response.status, raw)
        raise AzureError("Azure kept throttling the calls (429): try again in a minute")

    async def collect(
        self,
        path: str,
        version: str,
        params: dict[str, str],
        most: int,
        sized: bool = True,
        method: str = "GET",
        body: Any = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Up to `most` items of a collection, page after page (`nextLink`), and
        whether items are left beyond them. `sized` asks for pages of PAGE items; not
        every collection takes `$top`."""
        items: list[dict[str, Any]] = []
        sizes = {"$top": str(min(most, PAGE))} if sized else {}
        data = await self.call(method, path, version, {**params, **sizes}, body)
        while True:
            items += data.get("value", [])
            link = data.get("nextLink")
            if not link or len(items) >= most:
                return items[:most], bool(link) or len(items) > most
            data = await self.call(method, self.within(link), None, None, body)

    def within(self, link: str) -> str:
        """A next-page link as a path under the Resource Manager address. The token goes
        to Azure and nowhere else, so a link to another host is refused."""
        if not link.startswith(self._base + "/"):
            raise AzureError("Azure gave a next-page link to another address; stopped")
        return link[len(self._base) :]

    @staticmethod
    def _answer(status: int, raw: bytes) -> dict[str, Any]:
        try:
            data = json.loads(raw) if raw.strip() else {}
        except ValueError:
            data = {}
        if status == 401:
            raise AzureError("Azure refused the sign-in (401): sign in again")
        if status >= 400:
            error = data.get("error", {}) if isinstance(data, dict) else {}
            error = error if isinstance(error, dict) else {}
            message = error.get("message") or raw.decode(errors="replace")[:300]
            code = error.get("code")
            if code:
                message = f"{code}: {message}"
            if status == 403:
                message += " (403: the signed-in user's Azure role assignments do not allow this)"
            if status == 429:
                message += " (429: Azure throttles these calls; try again in a minute)"
            raise AzureError(f"Azure answered {status}: {message}")
        return data if isinstance(data, dict) else {"value": data}


def _retry_after(headers: Any) -> float | None:
    """How long Azure asks to wait, from Retry-After or Cost Management's own
    `x-ms-ratelimit-microsoft.costmanagement-*-retry-after`."""
    for name, value in headers.items():
        lower = name.lower()
        if lower == "retry-after" or (
            lower.startswith("x-ms-ratelimit") and "retry-after" in lower
        ):
            try:
                return float(value)
            except ValueError:
                continue
    return None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _wanted(limit: int | None) -> int:
    """How many items a search or log gives: `max_results` unless asked for more, and
    never more than `max_listed`."""
    most = int(SETTINGS["max_listed"])
    return max(1, min(limit or int(SETTINGS["max_results"]), most))


def _listed(limit: int | None) -> int:
    most = int(SETTINGS["max_listed"])
    return max(1, min(limit or most, most))


def _listing(key: str, rows: list[dict], more: bool, total: int | None = None) -> str:
    """Rows of a collection, whether that is all of them, and how many there are in
    all when Azure said."""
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


def _resource_id(value: str) -> str:
    """A resource id as a path: it must start at a subscription and stay a plain
    path (no query, no `..`), since the token goes with it."""
    rid = value.strip().rstrip("/")
    if not RESOURCE_ID.match(rid) or any(p in (".", "..") for p in rid.split("/")):
        raise AzureError(
            "a resource id starts with /subscriptions/<id>/ (as list_resources or "
            "query_resources give it)"
        )
    return quote(rid, safe="/()")


def _name(value: str, what: str) -> str:
    name = value.strip()
    if not name or "/" in name:
        raise AzureError(f"say which {what}")
    return quote(name, safe="()")


def _group_of(rid: str | None) -> str | None:
    """The resource group in a resource id."""
    parts = (rid or "").split("/")
    for i, part in enumerate(parts[:-1]):
        if part.lower() == "resourcegroups":
            return parts[i + 1]
    return None


def _type_of(rid: str) -> tuple[str, str] | None:
    """The provider namespace and resource type of a resource id, from its last
    `/providers/` on: `Microsoft.Sql/servers/a/databases/b` is `Microsoft.Sql` and
    `servers/databases`. None for a subscription or resource group."""
    parts = rid.strip("/").split("/")
    at = max((i for i, p in enumerate(parts) if p.lower() == "providers"), default=-1)
    if at < 0 or len(parts) < at + 4:
        return None
    rest = parts[at + 1 :]
    return rest[0], "/".join(rest[1::2])


def _day(value: str | None, fallback: date) -> date:
    if not value:
        return fallback
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError as error:
        raise AzureError(f"a date is written YYYY-MM-DD, not {value}") from error


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _resource_row(r: dict) -> dict:
    sku = r.get("sku") or {}
    return {
        "resource_id": r.get("id"),
        "name": r.get("name"),
        "type": r.get("type"),
        "location": r.get("location"),
        "resource_group": _group_of(r.get("id")),
        "kind": r.get("kind"),
        "sku": sku.get("name") if isinstance(sku, dict) else None,
        "tags": r.get("tags") or {},
    }


def _claims(token: str | None) -> dict[str, Any]:
    """The claims of an access token, read without checking the signature: only to say
    who is signed in, never to decide anything."""
    try:
        payload = (token or "").split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}


def _interval(hours: int) -> str:
    """A metric grain that gives at most about a hundred points."""
    if hours <= 6:
        return "PT5M"
    if hours <= 72:
        return "PT1H"
    if hours <= 336:
        return "PT6H"
    return "P1D"


def _cost_rows(properties: dict) -> list[dict]:
    """Cost Management's columns and rows as one dict per row."""
    names = [c.get("name") for c in properties.get("columns") or []]
    return [dict(zip(names, row, strict=False)) for row in properties.get("rows") or []]


class Azure:
    """The tools. Each runs with the signed-in user's own Azure role assignments."""

    def __init__(self, arm: Arm) -> None:
        self._arm = arm
        self._versions: dict[str, str] = {}

    # Reading

    async def whoami(self) -> str:
        """The signed-in account and its tenant, and the subscriptions it can see."""
        claims = _claims(self._arm.token)
        subscriptions, _ = await self._arm.collect(
            "/subscriptions", V_SUBSCRIPTIONS, {}, 1000, sized=False
        )
        return _json(
            {
                "name": claims.get("name"),
                "upn": claims.get("upn") or claims.get("unique_name"),
                "object_id": claims.get("oid"),
                "tenant_id": claims.get("tid"),
                "subscriptions": [
                    {"subscription_id": s.get("subscriptionId"), "name": s.get("displayName")}
                    for s in subscriptions
                ],
            }
        )

    async def list_subscriptions(self) -> str:
        """Every Azure subscription the user can see: id, name, state and tenant."""
        items, more = await self._arm.collect(
            "/subscriptions", V_SUBSCRIPTIONS, {}, _listed(None), sized=False
        )
        rows = [
            {
                "subscription_id": s.get("subscriptionId"),
                "name": s.get("displayName"),
                "state": s.get("state"),
                "tenant_id": s.get("tenantId"),
            }
            for s in items
        ]
        return _listing("subscriptions", rows, more)

    async def list_resource_groups(self, subscription: str | None = None) -> str:
        """The resource groups of a subscription (id or name; may be left out when the
        user sees only one), with location, state and tags."""
        sub = await self._subscription(subscription)
        items, more = await self._arm.collect(
            f"/subscriptions/{sub}/resourcegroups", V_RESOURCES, {}, _listed(None)
        )
        rows = [
            {
                "name": g.get("name"),
                "location": g.get("location"),
                "state": (g.get("properties") or {}).get("provisioningState"),
                "tags": g.get("tags") or {},
            }
            for g in items
        ]
        return _listing("resource_groups", sorted(rows, key=lambda r: r["name"] or ""), more)

    async def list_resources(
        self,
        subscription: str | None = None,
        resource_group: str | None = None,
        resource_type: str | None = None,
        name_contains: str | None = None,
        limit: int | None = None,
    ) -> str:
        """The resources of a subscription, or of one resource group in it, optionally
        of one type (e.g. `Microsoft.Compute/virtualMachines`) or with part of a name.
        For questions across subscriptions, or by property, use query_resources."""
        sub = await self._subscription(subscription)
        path = f"/subscriptions/{sub}"
        if resource_group:
            path += f"/resourceGroups/{_name(resource_group, 'resource group')}"
        params = {}
        if resource_type:
            params["$filter"] = f"resourceType eq '{resource_type.strip().replace(chr(39), '')}'"
        most = _listed(limit)
        words = (name_contains or "").strip().lower()
        if words:
            items, more = await self._arm.collect(
                path + "/resources", V_RESOURCES, params, int(SETTINGS["max_listed"])
            )
            items = [r for r in items if words in (r.get("name") or "").lower()]
            more, items = more or len(items) > most, items[:most]
        else:
            items, more = await self._arm.collect(path + "/resources", V_RESOURCES, params, most)
        return _listing("resources", [_resource_row(r) for r in items], more)

    async def get_resource(self, resource_id: str) -> str:
        """Everything Azure says about one resource (or resource group or subscription)
        by its id: properties, SKU, tags, identity. The API version is found by
        itself."""
        path = _resource_id(resource_id)
        version = await self._version(path)
        return _json(await self._arm.call("GET", path, version))

    async def query_resources(
        self,
        query: str,
        subscriptions: list[str] | None = None,
        limit: int | None = None,
    ) -> str:
        """An Azure Resource Graph query (KQL) over every subscription the user can see,
        or only the given ones (ids). The fastest way to find resources across
        subscriptions or by property, e.g.
        `Resources | where type =~ 'microsoft.compute/virtualmachines' | project name,
        resourceGroup, location, properties.hardwareProfile.vmSize`. Tables include
        Resources, ResourceContainers (subscriptions, resource groups),
        AdvisorResources, HealthResources, SecurityResources, PolicyResources and
        AuthorizationResources."""
        if not query.strip():
            raise AzureError("say what to query")
        most = _wanted(limit)
        body: dict[str, Any] = {
            "query": query,
            "options": {"$top": min(most, 1000), "resultFormat": "objectArray"},
        }
        if subscriptions:
            body["subscriptions"] = [await self._subscription(s) for s in subscriptions]
        rows: list[dict] = []
        total = None
        while True:
            data = await self._arm.call(
                "POST", "/providers/Microsoft.ResourceGraph/resources", V_GRAPH, None, body
            )
            if total is None and isinstance(data.get("totalRecords"), int):
                total = data["totalRecords"]
            page = data.get("data") or []
            rows += page if isinstance(page, list) else []
            token = data.get("$skipToken")
            if not token or len(rows) >= most or not page:
                more = bool(token) or len(rows) > most
                return _listing("rows", rows[:most], more, total)
            body["options"] = {
                "$top": min(most - len(rows), 1000),
                "$skipToken": token,
                "resultFormat": "objectArray",
            }

    async def costs(
        self,
        subscription: str | None = None,
        resource_group: str | None = None,
        start: str | None = None,
        end: str | None = None,
        group_by: Literal["resource_group", "service", "resource", "location", "meter", "none"]
        | None = "resource_group",
        daily: bool = False,
        limit: int | None = None,
    ) -> str:
        """Actual costs of a subscription or one resource group from `start` to `end`
        (YYYY-MM-DD, at most a year; the month so far if left out), grouped by resource
        group, service, resource, location or meter, largest first, with the total.
        `daily` gives one row per day and group. Needs Cost Management Reader (or
        Reader) on the scope. Today's costs show up with a delay of hours."""
        sub = await self._subscription(subscription)
        scope = f"/subscriptions/{sub}"
        if resource_group:
            scope += f"/resourceGroups/{_name(resource_group, 'resource group')}"
        today = datetime.now(UTC).date()
        first = _day(start, today.replace(day=1))
        last = _day(end, today)
        if last < first:
            raise AzureError("the end comes before the start")
        if (last - first).days > 366:
            raise AzureError("costs are given for at most a year at a time")
        dataset: dict[str, Any] = {
            "granularity": "Daily" if daily else "None",
            "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
        }
        if group_by and group_by != "none":
            dataset["grouping"] = [{"type": "Dimension", "name": GROUPINGS[group_by]}]
        body = {
            "type": "ActualCost",
            "timeframe": "Custom",
            "timePeriod": {
                "from": f"{first.isoformat()}T00:00:00Z",
                "to": f"{last.isoformat()}T23:59:59Z",
            },
            "dataset": dataset,
        }
        path = scope + "/providers/Microsoft.CostManagement/query"
        data = await self._arm.call("POST", path, V_COSTS, None, body)
        properties = data.get("properties") or {}
        rows = _cost_rows(properties)
        link = properties.get("nextLink")
        while link and len(rows) < int(SETTINGS["max_listed"]):
            data = await self._arm.call("POST", self._arm.within(link), None, None, body)
            properties = data.get("properties") or {}
            rows += _cost_rows(properties)
            link = properties.get("nextLink")
        cost_key = next(
            (k for k in ("Cost", "totalCost", "PreTaxCost") if rows and k in rows[0]), None
        )
        currency = next((r.get("Currency") for r in rows if r.get("Currency")), None)
        total = round(sum(float(r.get(cost_key) or 0) for r in rows), 2) if cost_key else 0.0
        answer_rows = []
        for r in rows:
            row: dict[str, Any] = {}
            if group_by and group_by != "none":
                row[group_by] = r.get(GROUPINGS[group_by])
            if daily:
                day = str(r.get("UsageDate") or "")
                row["day"] = f"{day[:4]}-{day[4:6]}-{day[6:8]}" if len(day) == 8 else day
            row["cost"] = round(float(r.get(cost_key) or 0), 2) if cost_key else None
            answer_rows.append(row)
        if not daily:
            answer_rows.sort(key=lambda r: -(r["cost"] or 0))
        most = _listed(limit) if daily else _wanted(limit)
        shown = answer_rows[:most]
        answer: dict[str, Any] = {
            "scope": scope,
            "from": first.isoformat(),
            "to": last.isoformat(),
            "currency": currency,
            "total": total,
            "rows": shown,
            "complete": len(shown) == len(answer_rows) and not link,
        }
        if not answer["complete"]:
            answer["note"] = (
                f"only the {len(shown)} largest of {len(answer_rows)} rows; the total "
                "covers them all"
                if not daily
                else f"only the first {len(shown)} rows"
            )
        return _json(answer)

    async def activity_log(
        self,
        subscription: str | None = None,
        resource_group: str | None = None,
        resource_id: str | None = None,
        days: int = 7,
        failed_only: bool = False,
        limit: int | None = None,
    ) -> str:
        """Who did what in Azure: the activity log of a subscription, one resource group
        or one resource over the last days (1 to 90), newest first, with the caller,
        the operation and whether it worked. `failed_only` for what went wrong."""
        if resource_id:
            path = _resource_id(resource_id)
            sub = path.split("/")[2]
        else:
            sub = await self._subscription(subscription)
        start = datetime.now(UTC) - timedelta(days=max(1, min(days, 90)))
        where = [f"eventTimestamp ge '{_iso(start)}'"]
        if resource_id:
            where.append(f"resourceUri eq '{resource_id.strip().rstrip('/')}'")
        elif resource_group:
            where.append(f"resourceGroupName eq '{resource_group.strip().replace(chr(39), '')}'")
        params = {
            "$filter": " and ".join(where),
            "$select": "eventTimestamp,operationName,status,subStatus,caller,resourceId,"
            "resourceGroupName,level,properties",
        }
        most = _wanted(limit)
        reach = int(SETTINGS["max_listed"]) if failed_only else most
        items, more = await self._arm.collect(
            f"/subscriptions/{sub}/providers/Microsoft.Insights/eventtypes/management/values",
            V_ACTIVITY,
            params,
            reach,
            sized=False,
        )
        rows = []
        for e in items:
            status = (e.get("status") or {}).get("value")
            if failed_only and status != "Failed":
                continue
            props = e.get("properties") or {}
            rows.append(
                {
                    "when": (e.get("eventTimestamp") or "")[:19] or None,
                    "operation": (e.get("operationName") or {}).get("localizedValue")
                    or (e.get("operationName") or {}).get("value"),
                    "status": status,
                    "sub_status": (e.get("subStatus") or {}).get("localizedValue") or None,
                    "caller": e.get("caller"),
                    "resource_id": e.get("resourceId"),
                    "level": e.get("level"),
                    "message": props.get("statusMessage")[:500]
                    if isinstance(props.get("statusMessage"), str)
                    else None,
                }
            )
        more = more or len(rows) > most
        return _listing("events", rows[:most], more)

    async def metrics(
        self,
        resource_id: str,
        names: list[str] | None = None,
        hours: int = 24,
        aggregation: Literal["Average", "Maximum", "Minimum", "Total", "Count"] = "Average",
    ) -> str:
        """Azure Monitor metrics of one resource over the last hours (1 to 720), e.g.
        `Percentage CPU` of a virtual machine, `Requests` of an app or `UsedCapacity` of
        a storage account. Without names it lists the metrics the resource has, with
        their units; ask again with the names wanted."""
        path = _resource_id(resource_id)
        base = path + "/providers/Microsoft.Insights"
        if not names:
            data = await self._arm.call("GET", base + "/metricDefinitions", V_METRICS)
            rows = [
                {
                    "name": (d.get("name") or {}).get("value"),
                    "title": (d.get("name") or {}).get("localizedValue"),
                    "unit": d.get("unit"),
                    "aggregations": d.get("supportedAggregationTypes") or [],
                }
                for d in data.get("value", [])
            ]
            return _json({"metrics": rows, "note": "ask again with names to get values"})
        span = max(1, min(hours, 720))
        end = datetime.now(UTC)
        params = {
            "metricnames": ",".join(n.strip() for n in names if n.strip()),
            "timespan": f"{_iso(end - timedelta(hours=span))}/{_iso(end)}",
            "interval": _interval(span),
            "aggregation": aggregation,
        }
        data = await self._arm.call("GET", base + "/metrics", V_METRICS, params)
        key = aggregation.lower()
        out = []
        for m in data.get("value", []):
            points = []
            for series in m.get("timeseries") or []:
                for p in series.get("data") or []:
                    if p.get(key) is not None:
                        points.append({"time": (p.get("timeStamp") or "")[:16], key: p[key]})
            values = [p[key] for p in points]
            summary: dict[str, Any] = {}
            if values:
                summary = {
                    "min": min(values),
                    "max": max(values),
                    "average": round(sum(values) / len(values), 3),
                    "last": values[-1],
                }
            out.append(
                {
                    "name": (m.get("name") or {}).get("value"),
                    "unit": m.get("unit"),
                    "interval": params["interval"],
                    "summary": summary,
                    "points": points,
                }
            )
        return _json({"aggregation": aggregation, "metrics": out})

    async def role_assignments(self, scope: str, include_below: bool = False) -> str:
        """Who holds which Azure role on a scope: a subscription id, or a resource group
        or resource id. Gives the assignments at the scope and those inherited from
        above; `include_below` adds those on resource groups and resources under it.
        Principals are object ids with their kind (user, group, service principal);
        look users and groups up in Entra."""
        path = await self._scope(scope)
        params = {} if include_below else {"$filter": "atScope()"}
        items, more = await self._arm.collect(
            path + "/providers/Microsoft.Authorization/roleAssignments",
            V_AUTHORIZATION,
            params,
            int(SETTINGS["max_listed"]),
            sized=False,
        )
        names: dict[str, str | None] = {}
        rows = []
        for a in items:
            props = a.get("properties") or {}
            definition = props.get("roleDefinitionId") or ""
            if definition and definition not in names:
                names[definition] = await self._role_name(definition)
            rows.append(
                {
                    "role": names.get(definition),
                    "principal_id": props.get("principalId"),
                    "principal_type": props.get("principalType"),
                    "scope": props.get("scope"),
                    "inherited": (props.get("scope") or "").lower() != path.lower(),
                    "condition": props.get("condition"),
                }
            )
        return _listing("role_assignments", rows, more)

    async def advisor_recommendations(
        self,
        subscription: str | None = None,
        category: Literal["Cost", "Security", "Reliability", "Performance", "OperationalExcellence"]
        | None = None,
        limit: int | None = None,
    ) -> str:
        """Azure Advisor's recommendations for a subscription, optionally of one
        category, with the resource, the impact and, for cost, the savings."""
        sub = await self._subscription(subscription)
        params = {"$filter": f"Category eq '{category}'"} if category else {}
        items, more = await self._arm.collect(
            f"/subscriptions/{sub}/providers/Microsoft.Advisor/recommendations",
            V_ADVISOR,
            params,
            _listed(limit),
        )
        rows = []
        for r in items:
            props = r.get("properties") or {}
            short = props.get("shortDescription") or {}
            extra = props.get("extendedProperties") or {}
            row = {
                "category": props.get("category"),
                "impact": props.get("impact"),
                "problem": short.get("problem"),
                "solution": short.get("solution"),
                "resource_id": (props.get("resourceMetadata") or {}).get("resourceId"),
                "impacted": props.get("impactedValue"),
            }
            if extra.get("annualSavingsAmount") or extra.get("savingsAmount"):
                row["savings"] = {
                    "monthly": extra.get("savingsAmount"),
                    "yearly": extra.get("annualSavingsAmount"),
                    "currency": extra.get("savingsCurrency"),
                }
            rows.append(row)
        order = {"High": 0, "Medium": 1, "Low": 2}
        rows.sort(key=lambda r: order.get(r["impact"] or "", 3))
        return _listing("recommendations", rows, more)

    # Changing

    async def set_power_state(
        self,
        resource_id: str,
        action: Literal["start", "stop", "deallocate", "restart"],
    ) -> str:
        """Starts, stops or restarts a virtual machine or a web app (App Service or
        Function app). For a virtual machine, `deallocate` also stops paying for its
        compute; `stop` only powers it off and it is still billed. Azure carries it out
        in the background."""
        path = _resource_id(resource_id)
        found = _type_of(path)
        kind = "/".join(found).lower() if found else ""
        actions = POWER.get(kind)
        if not actions:
            raise AzureError("only virtual machines and web apps are started and stopped here")
        if action not in actions:
            raise AzureError(f"a {found[1] if found else 'resource'} cannot {action}")
        await self._arm.call("POST", f"{path}/{actions[action]}", POWER_VERSIONS[kind])
        return _json({"resource_id": resource_id.strip(), "action": action, "accepted": True})

    async def set_tags(
        self,
        resource_id: str,
        tags: dict[str, str] | None = None,
        remove: list[str] | None = None,
        replace: bool = False,
    ) -> str:
        """Sets tags on a resource, resource group or subscription: `tags` are added or
        changed, `remove` names tags to take off, and `replace` makes `tags` the only
        ones. Answers the tags before and after."""
        path = _resource_id(resource_id)
        if not tags and not remove and not replace:
            raise AzureError("say which tags to set or remove")
        endpoint = path + "/providers/Microsoft.Resources/tags/default"
        current = await self._arm.call("GET", endpoint, V_RESOURCES)
        before = dict((current.get("properties") or {}).get("tags") or {})
        after = {} if replace else dict(before)
        after.update({str(k): str(v) for k, v in (tags or {}).items()})
        for key in remove or []:
            after.pop(key, None)
        if len(after) > 50:
            raise AzureError("Azure allows at most 50 tags")
        await self._arm.call("PUT", endpoint, V_RESOURCES, None, {"properties": {"tags": after}})
        return _json({"resource_id": resource_id.strip(), "before": before, "after": after})

    # Helpers

    async def _subscription(self, value: str | None) -> str:
        """A subscription by id or name; left out, the only one the user sees."""
        wanted = (value or "").strip()
        if GUID.match(wanted):
            return wanted
        items, _ = await self._arm.collect("/subscriptions", V_SUBSCRIPTIONS, {}, 1000, sized=False)
        if not wanted:
            if len(items) == 1:
                return items[0]["subscriptionId"]
            if not items:
                raise AzureError("the signed-in user sees no Azure subscription")
            names = ", ".join(f"{s.get('displayName')} ({s.get('subscriptionId')})" for s in items)
            raise AzureError(f"say which subscription: {names}")
        found = [s for s in items if (s.get("displayName") or "").lower() == wanted.lower()]
        if len(found) != 1:
            raise AzureError(f"no single subscription named {wanted}: try list_subscriptions")
        return found[0]["subscriptionId"]

    async def _scope(self, value: str) -> str:
        """A role scope: a subscription id or name, or a resource (group) id."""
        if value.strip().startswith("/"):
            return _resource_id(value)
        return f"/subscriptions/{await self._subscription(value)}"

    async def _version(self, path: str) -> str:
        """The newest stable API version of a resource's type, from its provider."""
        found = _type_of(path)
        if not found:
            return V_RESOURCES if "/resourcegroups/" in path.lower() else V_SUBSCRIPTIONS
        namespace, kind = found
        key = f"{namespace}/{kind}".lower()
        if key not in self._versions:
            sub = path.split("/")[2]
            provider = await self._arm.call(
                "GET", f"/subscriptions/{sub}/providers/{quote(namespace)}", V_RESOURCES
            )
            for t in provider.get("resourceTypes") or []:
                versions = sorted(t.get("apiVersions") or [], reverse=True)
                stable = [v for v in versions if "preview" not in v]
                if versions:
                    self._versions[f"{namespace}/{t.get('resourceType')}".lower()] = (
                        stable or versions
                    )[0]
            if key not in self._versions:
                raise AzureError(f"Azure knows no resource type {namespace}/{kind}")
        return self._versions[key]

    async def _role_name(self, definition: str) -> str | None:
        """A role's name from its definition id."""
        path = definition.strip()
        try:
            if not path.lower().startswith("/providers/microsoft.authorization/roledefinitions/"):
                path = _resource_id(path)
            data = await self._arm.call("GET", quote(path, safe="/"), V_AUTHORIZATION)
        except AzureError:
            return definition.rsplit("/", 1)[-1]
        return (data.get("properties") or {}).get("roleName")


READING = [
    "whoami",
    "list_subscriptions",
    "list_resource_groups",
    "list_resources",
    "get_resource",
    "query_resources",
    "costs",
    "activity_log",
    "metrics",
    "role_assignments",
    "advisor_recommendations",
]
WRITING = ["set_power_state", "set_tags"]


def server(azure: Azure) -> MCPServer:
    mcp = MCPServer("azure")
    for name in READING + ([] if SETTINGS["read_only"] else WRITING):
        mcp.tool()(getattr(azure, name))
    return mcp


if __name__ == "__main__":
    if sys.argv[1:2]:
        raise SystemExit(f"unknown command {sys.argv[1]}")
    server(
        Azure(
            Arm(
                os.environ.get("AIOS_ACCESS_TOKEN"),
                token_file=os.environ.get("AIOS_ACCESS_TOKEN_FILE"),
            )
        )
    ).run()
