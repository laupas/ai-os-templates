"""The connector's own tests, against a fake Azure Resource Manager. Run them with
ai-os's Python, in the ai-os clone: `uv run pytest <config>/code/azure/tests`."""

import base64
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

import server as azure  # noqa: E402

SUB = "00000000-1111-2222-3333-444444444444"
OTHER = "99999999-1111-2222-3333-444444444444"
VM = f"/subscriptions/{SUB}/resourceGroups/rg-app/providers/Microsoft.Compute/virtualMachines/vm1"
SITE = f"/subscriptions/{SUB}/resourceGroups/rg-app/providers/Microsoft.Web/sites/web1"
DB = f"/subscriptions/{SUB}/resourceGroups/rg-db/providers/Microsoft.Sql/servers/s1/databases/d1"


class FakeArm:
    """Records each request and answers from `answers`, keyed by method and raw path
    (with the query, when an answer is keyed so, else without). A list of answers is
    given one after the other."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.answers: dict[str, object] = {}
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
            }
        )
        with_query = f"{request.method} {request.rel_url.path_qs}"
        found = self.answers.get(with_query) or self.answers.get(key, (200, {}))
        if isinstance(found, list):
            found = found.pop(0) if len(found) > 1 else found[0]
        status, answer, *headers = found  # type: ignore[misc]
        return web.json_response(answer, status=status, headers=headers[0] if headers else None)

    @property
    def base(self) -> str:
        return str(self.server.make_url("")).rstrip("/")


@pytest.fixture
async def arm():  # type: ignore[no-untyped-def]
    fake = FakeArm()
    await fake.server.start_server()
    yield fake
    await fake.server.close()


def _token(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"x.{body}.y"


def _azure(fake: FakeArm, token: str | None = "tok") -> azure.Azure:
    return azure.Azure(azure.Arm(token, fake.base))


SUBSCRIPTIONS = {
    "value": [{"subscriptionId": SUB, "displayName": "Production", "state": "Enabled"}]
}
TWO_SUBSCRIPTIONS = {
    "value": [
        {"subscriptionId": SUB, "displayName": "Production"},
        {"subscriptionId": OTHER, "displayName": "Test"},
    ]
}


async def test_without_a_sign_in_nothing_is_called(arm) -> None:
    with pytest.raises(azure.AzureError, match="not signed in"):
        await _azure(arm, token=None).list_subscriptions()
    assert arm.requests == []


async def test_whoami_reads_the_token_and_the_subscriptions(arm) -> None:
    arm.answers["GET /subscriptions"] = (200, SUBSCRIPTIONS)
    token = _token({"name": "Ada", "upn": "ada@contoso.com", "oid": "o1", "tid": "t1"})
    me = json.loads(await _azure(arm, token).whoami())
    assert me["upn"] == "ada@contoso.com" and me["tenant_id"] == "t1"
    assert me["subscriptions"] == [{"subscription_id": SUB, "name": "Production"}]
    assert arm.requests[0]["auth"] == f"Bearer {token}"
    assert arm.requests[0]["query"]["api-version"] == azure.V_SUBSCRIPTIONS


async def test_the_only_subscription_is_taken_when_none_is_named(arm) -> None:
    arm.answers["GET /subscriptions"] = (200, SUBSCRIPTIONS)
    arm.answers[f"GET /subscriptions/{SUB}/resourcegroups"] = (
        200,
        {"value": [{"name": "rg-b", "location": "westeurope"}, {"name": "rg-a"}]},
    )
    listed = json.loads(await _azure(arm).list_resource_groups())
    assert [g["name"] for g in listed["resource_groups"]] == ["rg-a", "rg-b"]


async def test_several_subscriptions_must_be_named(arm) -> None:
    arm.answers["GET /subscriptions"] = (200, TWO_SUBSCRIPTIONS)
    with pytest.raises(azure.AzureError, match="say which subscription: Production"):
        await _azure(arm).list_resource_groups()


async def test_a_subscription_is_found_by_name(arm) -> None:
    arm.answers["GET /subscriptions"] = (200, TWO_SUBSCRIPTIONS)
    await _azure(arm).list_resource_groups("test")
    assert arm.requests[1]["key"] == f"GET /subscriptions/{OTHER}/resourcegroups"


async def test_resources_are_filtered_by_type_and_follow_the_pages(arm) -> None:
    path = f"/subscriptions/{SUB}/resourceGroups/rg-app/resources"
    arm.answers[f"GET {path}"] = (
        200,
        {
            "value": [{"id": VM, "name": "vm1", "type": "Microsoft.Compute/virtualMachines"}],
            "nextLink": f"{arm.base}{path}?page=2",
        },
    )
    arm.answers[f"GET {path}?page=2"] = (200, {"value": [{"id": VM + "x", "name": "vm2"}]})
    listed = json.loads(
        await _azure(arm).list_resources(
            SUB, "rg-app", resource_type="Microsoft.Compute/virtualMachines"
        )
    )
    assert arm.requests[0]["query"]["$filter"] == (
        "resourceType eq 'Microsoft.Compute/virtualMachines'"
    )
    assert [r["name"] for r in listed["resources"]] == ["vm1", "vm2"]
    assert listed["resources"][0]["resource_group"] == "rg-app" and listed["complete"]


async def test_a_next_page_link_to_another_host_is_refused(arm) -> None:
    arm.answers[f"GET /subscriptions/{SUB}/resources"] = (
        200,
        {"value": [{"id": VM}], "nextLink": "https://evil.example/steal"},
    )
    with pytest.raises(azure.AzureError, match="another address"):
        await _azure(arm).list_resources(SUB)
    assert len(arm.requests) == 1


async def test_resources_are_matched_by_part_of_the_name(arm) -> None:
    arm.answers[f"GET /subscriptions/{SUB}/resources"] = (
        200,
        {"value": [{"id": VM, "name": "vm-web"}, {"id": SITE, "name": "db"}]},
    )
    listed = json.loads(await _azure(arm).list_resources(SUB, name_contains="WEB"))
    assert [r["name"] for r in listed["resources"]] == ["vm-web"]


@pytest.mark.parametrize(
    "bad",
    [
        "/subscriptions/x/resourceGroups/a",
        f"/subscriptions/{SUB}/../../tenants",
        f"/subscriptions/{SUB}/resourceGroups/a?api-version=1",
        "https://evil.example/x",
    ],
)
async def test_a_bad_resource_id_is_refused(arm, bad) -> None:
    with pytest.raises(azure.AzureError, match="resource id"):
        await _azure(arm).get_resource(bad)
    assert arm.requests == []


async def test_a_resource_is_read_with_the_newest_stable_version(arm) -> None:
    arm.answers[f"GET /subscriptions/{SUB}/providers/Microsoft.Sql"] = (
        200,
        {
            "resourceTypes": [
                {"resourceType": "servers", "apiVersions": ["2023-08-01"]},
                {
                    "resourceType": "servers/databases",
                    "apiVersions": ["2024-05-01-preview", "2023-08-01", "2021-11-01"],
                },
            ]
        },
    )
    arm.answers[f"GET {DB}"] = (200, {"id": DB, "properties": {"status": "Online"}})
    found = _azure(arm)
    resource = json.loads(await found.get_resource(DB))
    assert resource["properties"]["status"] == "Online"
    assert arm.requests[1]["query"]["api-version"] == "2023-08-01"
    await found.get_resource(DB)
    assert len(arm.requests) == 3  # the version is looked up once


async def test_a_resource_group_needs_no_provider(arm) -> None:
    await _azure(arm).get_resource(f"/subscriptions/{SUB}/resourceGroups/rg-app")
    assert arm.requests[0]["query"]["api-version"] == azure.V_RESOURCES


async def test_a_resource_graph_query_follows_the_skip_token(arm) -> None:
    key = "POST /providers/Microsoft.ResourceGraph/resources"
    arm.answers[key] = [
        (200, {"totalRecords": 3, "data": [{"name": "a"}, {"name": "b"}], "$skipToken": "t"}),
        (200, {"totalRecords": 3, "data": [{"name": "c"}]}),
    ]
    listed = json.loads(
        await _azure(arm).query_resources("Resources | project name", [SUB], limit=10)
    )
    assert [r["name"] for r in listed["rows"]] == ["a", "b", "c"] and listed["complete"]
    first, second = arm.requests[0]["body"], arm.requests[1]["body"]
    assert first["subscriptions"] == [SUB] and first["options"]["$top"] == 10
    assert second["options"]["$skipToken"] == "t" and second["options"]["$top"] == 8


async def test_a_resource_graph_query_says_when_it_is_cut(arm) -> None:
    arm.answers["POST /providers/Microsoft.ResourceGraph/resources"] = (
        200,
        {"totalRecords": 40, "data": [{"n": i} for i in range(25)], "$skipToken": "t"},
    )
    listed = json.loads(await _azure(arm).query_resources("Resources"))
    assert len(listed["rows"]) == 25 and listed["complete"] is False
    assert listed["total"] == 40 and "body" not in listed


async def test_costs_are_grouped_and_largest_first(arm) -> None:
    path = f"/subscriptions/{SUB}/providers/Microsoft.CostManagement/query"
    arm.answers[f"POST {path}"] = (
        200,
        {
            "properties": {
                "columns": [
                    {"name": "Cost"},
                    {"name": "ResourceGroupName"},
                    {"name": "Currency"},
                ],
                "rows": [[10.004, "rg-a", "CHF"], [90.5, "rg-b", "CHF"]],
            }
        },
    )
    answer = json.loads(await _azure(arm).costs(SUB, start="2026-11-01", end="2026-11-30"))
    body = arm.requests[0]["body"]
    assert body["timePeriod"] == {"from": "2026-11-01T00:00:00Z", "to": "2026-11-30T23:59:59Z"}
    assert body["dataset"]["grouping"] == [{"type": "Dimension", "name": "ResourceGroupName"}]
    assert answer["total"] == 100.5 and answer["currency"] == "CHF"
    assert answer["rows"] == [
        {"resource_group": "rg-b", "cost": 90.5},
        {"resource_group": "rg-a", "cost": 10.0},
    ]


async def test_daily_costs_of_a_resource_group(arm) -> None:
    path = f"/subscriptions/{SUB}/resourceGroups/rg-a/providers/Microsoft.CostManagement/query"
    arm.answers[f"POST {path}"] = (
        200,
        {
            "properties": {
                "columns": [{"name": "Cost"}, {"name": "UsageDate"}, {"name": "Currency"}],
                "rows": [[1.5, 20261101, "EUR"], [2.5, 20261102, "EUR"]],
            }
        },
    )
    answer = json.loads(
        await _azure(arm).costs(
            SUB, "rg-a", "2026-11-01", "2026-11-02", group_by="none", daily=True
        )
    )
    assert arm.requests[0]["body"]["dataset"]["granularity"] == "Daily"
    assert "grouping" not in arm.requests[0]["body"]["dataset"]
    assert answer["rows"] == [
        {"day": "2026-11-01", "cost": 1.5},
        {"day": "2026-11-02", "cost": 2.5},
    ]


async def test_costs_refuse_more_than_a_year(arm) -> None:
    with pytest.raises(azure.AzureError, match="at most a year"):
        await _azure(arm).costs(SUB, start="2024-01-01", end="2026-01-01")


async def test_a_short_throttle_is_waited_out(arm, monkeypatch) -> None:
    waits = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(azure.asyncio, "sleep", sleep)
    path = f"/subscriptions/{SUB}/providers/Microsoft.CostManagement/query"
    arm.answers[f"POST {path}"] = [
        (
            429,
            {"error": {"code": "TooManyRequests", "message": "slow down"}},
            {"x-ms-ratelimit-microsoft.costmanagement-entity-retry-after": "3"},
        ),
        (200, {"properties": {"columns": [], "rows": []}}),
    ]
    answer = json.loads(await _azure(arm).costs(SUB, start="2026-11-01", end="2026-11-02"))
    assert waits == [3.0] and answer["total"] == 0.0


async def test_a_long_throttle_is_reported(arm) -> None:
    arm.answers[f"GET /subscriptions/{SUB}/resourcegroups"] = (
        429,
        {"error": {"code": "TooManyRequests", "message": "slow down"}},
        {"Retry-After": "600"},
    )
    with pytest.raises(azure.AzureError, match="429: TooManyRequests"):
        await _azure(arm).list_resource_groups(SUB)


async def test_a_403_says_the_role_is_missing(arm) -> None:
    arm.answers[f"GET /subscriptions/{SUB}/resourcegroups"] = (
        403,
        {"error": {"code": "AuthorizationFailed", "message": "no"}},
    )
    with pytest.raises(azure.AzureError, match="role assignments do not allow"):
        await _azure(arm).list_resource_groups(SUB)


async def test_the_activity_log_of_a_resource_shows_only_failures(arm) -> None:
    path = f"/subscriptions/{SUB}/providers/Microsoft.Insights/eventtypes/management/values"
    arm.answers[f"GET {path}"] = (
        200,
        {
            "value": [
                {
                    "eventTimestamp": "2026-12-01T10:00:00.123Z",
                    "operationName": {"localizedValue": "Restart Virtual Machine"},
                    "status": {"value": "Failed"},
                    "caller": "ada@contoso.com",
                    "properties": {"statusMessage": "quota"},
                },
                {"status": {"value": "Succeeded"}},
            ]
        },
    )
    listed = json.loads(await _azure(arm).activity_log(resource_id=VM, days=200, failed_only=True))
    flt = arm.requests[0]["query"]["$filter"]
    assert f"resourceUri eq '{VM}'" in flt and "eventTimestamp ge '" in flt
    assert listed["events"] == [
        {
            "when": "2026-12-01T10:00:00",
            "operation": "Restart Virtual Machine",
            "status": "Failed",
            "sub_status": None,
            "caller": "ada@contoso.com",
            "resource_id": None,
            "level": None,
            "message": "quota",
        }
    ]


async def test_metrics_without_names_list_the_definitions(arm) -> None:
    arm.answers[f"GET {VM}/providers/Microsoft.Insights/metricDefinitions"] = (
        200,
        {"value": [{"name": {"value": "Percentage CPU"}, "unit": "Percent"}]},
    )
    listed = json.loads(await _azure(arm).metrics(VM))
    assert listed["metrics"][0]["name"] == "Percentage CPU"


async def test_metrics_give_points_and_a_summary(arm) -> None:
    arm.answers[f"GET {VM}/providers/Microsoft.Insights/metrics"] = (
        200,
        {
            "value": [
                {
                    "name": {"value": "Percentage CPU"},
                    "unit": "Percent",
                    "timeseries": [
                        {
                            "data": [
                                {"timeStamp": "2026-12-01T10:00:00Z", "maximum": 40},
                                {"timeStamp": "2026-12-01T11:00:00Z"},
                                {"timeStamp": "2026-12-01T12:00:00Z", "maximum": 90},
                            ]
                        }
                    ],
                }
            ]
        },
    )
    answer = json.loads(
        await _azure(arm).metrics(VM, ["Percentage CPU"], hours=24, aggregation="Maximum")
    )
    query = arm.requests[0]["query"]
    assert query["metricnames"] == "Percentage CPU" and query["interval"] == "PT1H"
    assert query["aggregation"] == "Maximum"
    metric = answer["metrics"][0]
    assert len(metric["points"]) == 2
    assert metric["summary"] == {"min": 40, "max": 90, "average": 65.0, "last": 90}


async def test_role_assignments_name_the_roles_and_say_what_is_inherited(arm) -> None:
    scope = f"/subscriptions/{SUB}/resourceGroups/rg-app"
    reader = f"/subscriptions/{SUB}/providers/Microsoft.Authorization/roleDefinitions/r1"
    arm.answers[f"GET {scope}/providers/Microsoft.Authorization/roleAssignments"] = (
        200,
        {
            "value": [
                {
                    "properties": {
                        "roleDefinitionId": reader,
                        "principalId": "p1",
                        "principalType": "User",
                        "scope": scope,
                    }
                },
                {
                    "properties": {
                        "roleDefinitionId": reader,
                        "principalId": "p2",
                        "principalType": "Group",
                        "scope": f"/subscriptions/{SUB}",
                    }
                },
            ]
        },
    )
    arm.answers[f"GET {reader}"] = (200, {"properties": {"roleName": "Reader"}})
    listed = json.loads(await _azure(arm).role_assignments(scope))
    assert arm.requests[0]["query"]["$filter"] == "atScope()"
    assert [(a["role"], a["inherited"]) for a in listed["role_assignments"]] == [
        ("Reader", False),
        ("Reader", True),
    ]
    assert len(arm.requests) == 2  # each role is looked up once


async def test_advisor_recommendations_with_savings_highest_impact_first(arm) -> None:
    arm.answers[f"GET /subscriptions/{SUB}/providers/Microsoft.Advisor/recommendations"] = (
        200,
        {
            "value": [
                {"properties": {"category": "Cost", "impact": "Low"}},
                {
                    "properties": {
                        "category": "Cost",
                        "impact": "High",
                        "shortDescription": {"problem": "idle VM"},
                        "extendedProperties": {"savingsAmount": "50", "savingsCurrency": "USD"},
                    }
                },
            ]
        },
    )
    listed = json.loads(await _azure(arm).advisor_recommendations(SUB, "Cost"))
    assert arm.requests[0]["query"]["$filter"] == "Category eq 'Cost'"
    first = listed["recommendations"][0]
    assert first["impact"] == "High" and first["savings"]["monthly"] == "50"


async def test_a_virtual_machine_is_deallocated(arm) -> None:
    arm.answers[f"POST {VM}/deallocate"] = (202, {})
    answer = json.loads(await _azure(arm).set_power_state(VM, "deallocate"))
    assert answer["accepted"] and arm.requests[0]["query"]["api-version"] == azure.V_COMPUTE


async def test_a_stopped_virtual_machine_is_powered_off(arm) -> None:
    await _azure(arm).set_power_state(VM, "stop")
    assert arm.requests[0]["key"] == f"POST {VM}/powerOff"


async def test_a_web_app_is_restarted_but_not_deallocated(arm) -> None:
    await _azure(arm).set_power_state(SITE, "restart")
    assert arm.requests[0]["key"] == f"POST {SITE}/restart"
    with pytest.raises(azure.AzureError, match="cannot deallocate"):
        await _azure(arm).set_power_state(SITE, "deallocate")


async def test_other_resources_are_not_powered(arm) -> None:
    with pytest.raises(azure.AzureError, match="only virtual machines and web apps"):
        await _azure(arm).set_power_state(DB, "stop")
    assert arm.requests == []


async def test_tags_are_merged_and_removed(arm) -> None:
    endpoint = f"{VM}/providers/Microsoft.Resources/tags/default"
    arm.answers[f"GET {endpoint}"] = (200, {"properties": {"tags": {"env": "dev", "old": "x"}}})
    answer = json.loads(
        await _azure(arm).set_tags(VM, {"env": "prod", "owner": "ada"}, remove=["old"])
    )
    assert arm.requests[1]["key"] == f"PUT {endpoint}"
    assert arm.requests[1]["body"] == {"properties": {"tags": {"env": "prod", "owner": "ada"}}}
    assert answer["before"] == {"env": "dev", "old": "x"}


async def test_tags_are_replaced(arm) -> None:
    endpoint = f"{VM}/providers/Microsoft.Resources/tags/default"
    arm.answers[f"GET {endpoint}"] = (200, {"properties": {"tags": {"env": "dev"}}})
    await _azure(arm).set_tags(VM, {"owner": "ada"}, replace=True)
    assert arm.requests[1]["body"] == {"properties": {"tags": {"owner": "ada"}}}


async def _tools(settings: dict) -> list[str]:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER)],
        env={"AIOS_CONNECTOR_SETTINGS": json.dumps(settings), "PATH": os.environ["PATH"]},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        return sorted(t.name for t in (await session.list_tools()).tools)


async def test_read_only_offers_no_changes() -> None:
    every = await _tools({})
    reading = await _tools({"read_only": True})
    assert sorted(azure.READING + azure.WRITING) == every
    assert sorted(azure.READING) == reading


async def test_without_a_token_the_server_says_to_sign_in() -> None:
    params = StdioServerParameters(
        command=sys.executable, args=[str(SERVER)], env={"PATH": os.environ["PATH"]}
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("list_subscriptions", {})
    assert result.is_error
    assert "not signed in" in result.content[0].text


def test_each_call_takes_the_token_ai_os_has_now(tmp_path) -> None:
    """ai-os rewrites the file with every renewal; a turn outlives its first token."""
    path = tmp_path / "token"
    client = azure.Arm("started", token_file=str(path))
    assert client._token == "started"  # no file yet: what the turn started with
    path.write_text("renewed")
    assert client._token == "renewed"
    path.write_text("renewed again")
    assert client._token == "renewed again"
