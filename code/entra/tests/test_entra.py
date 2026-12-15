"""The connector's own tests, against a fake Graph. Run them with ai-os's Python, in
the ai-os clone: `uv run pytest <config>/code/entra/tests`."""

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

SERVER = Path(__file__).parents[1] / "server.py"
sys.path.insert(0, str(SERVER.parent))

import server as entra  # noqa: E402

GROUP_ID = "11111111-2222-3333-4444-555555555555"


class FakeGraph:
    """Records each request and answers from `answers`, keyed by method and raw path
    (with the query, when an answer is keyed so, else without)."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.answers: dict[str, tuple[int, dict]] = {}
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._handle)
        self.server = TestServer(app)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        key = f"{request.method} {request.rel_url.raw_path}"
        self.requests.append(
            {
                "key": key,
                "query": dict(request.query),
                "body": json.loads(raw) if raw else None,
                "auth": request.headers.get("Authorization"),
                "consistency": request.headers.get("ConsistencyLevel"),
            }
        )
        with_query = f"{request.method} {request.rel_url.raw_path_qs}"
        status, answer = self.answers.get(with_query) or self.answers.get(key, (200, {}))
        if status == 204:
            return web.Response(status=204)
        return web.json_response(answer, status=status)

    @property
    def base(self) -> str:
        return str(self.server.make_url("")).rstrip("/")


@pytest.fixture
async def graph():  # type: ignore[no-untyped-def]
    fake = FakeGraph()
    await fake.server.start_server()
    yield fake
    await fake.server.close()


def _entra(fake: FakeGraph, token: str | None = "tok") -> entra.Entra:
    return entra.Entra(entra.Graph(token, fake.base))


ADA = {"id": "u1", "displayName": "Ada Muster", "userPrincipalName": "ada@contoso.com"}
BOB = {"id": "u2", "displayName": "Bob Beispiel", "userPrincipalName": "bob@contoso.com"}
TEAM = {
    "id": GROUP_ID,
    "displayName": "Team IT",
    "securityEnabled": True,
    "mailEnabled": False,
    "groupTypes": [],
}


async def test_without_a_sign_in_nothing_is_called(graph) -> None:
    with pytest.raises(entra.GraphError, match="not signed in"):
        await _entra(graph, token=None).find_users("ada")
    assert graph.requests == []


async def test_users_are_searched_with_consistency_eventual(graph) -> None:
    graph.answers["GET /users"] = (200, {"value": [{**ADA, "accountEnabled": True}]})
    listed = json.loads(await _entra(graph).find_users('Ada "M'))
    request = graph.requests[0]
    assert request["consistency"] == "eventual" and request["auth"] == "Bearer tok"
    assert request["query"]["$search"] == (
        '"displayName:Ada M" OR "mail:Ada M" OR "userPrincipalName:Ada M"'
    )
    assert request["query"]["$top"] == "25"
    assert listed["complete"] is True
    assert listed["users"] == [
        {
            "user_id": "u1",
            "name": "Ada Muster",
            "upn": "ada@contoso.com",
            "mail": None,
            "job_title": None,
            "department": None,
            "enabled": True,
            "type": None,
        }
    ]


async def test_a_user_is_read_with_the_manager(graph) -> None:
    graph.answers["GET /users/ada@contoso.com"] = (200, ADA)
    graph.answers["GET /users/u1/manager"] = (200, BOB)
    user = json.loads(await _entra(graph).get_user("ada@contoso.com"))
    assert user["user_id"] == "u1" and user["manager"] == {"user_id": "u2", "name": "Bob Beispiel"}


async def test_a_user_without_a_manager_has_none(graph) -> None:
    graph.answers["GET /users/u1"] = (200, ADA)
    graph.answers["GET /users/u1/manager"] = (404, {"error": {"message": "not found"}})
    user = json.loads(await _entra(graph).get_user("u1"))
    assert user["manager"] is None


async def test_a_mail_address_that_is_no_upn_is_looked_up_by_mail(graph) -> None:
    graph.answers["GET /users/ada.muster@contoso.com"] = (404, {"error": {"message": "no"}})
    graph.answers["GET /users"] = (200, {"value": [ADA]})
    graph.answers["GET /users/u1/manager"] = (404, {})
    user = json.loads(await _entra(graph).get_user("ada.muster@contoso.com"))
    assert user["user_id"] == "u1"
    assert graph.requests[1]["query"]["$filter"] == "mail eq 'ada.muster@contoso.com'"


async def test_memberships_tell_groups_from_roles(graph) -> None:
    graph.answers["GET /users/u1"] = (200, ADA)
    graph.answers["GET /users/u1/transitiveMemberOf"] = (
        200,
        {
            "value": [
                {**TEAM, "@odata.type": "#microsoft.graph.group"},
                {"@odata.type": "#microsoft.graph.directoryRole", "id": "r1", "displayName": "X"},
            ]
        },
    )
    listed = json.loads(await _entra(graph).user_memberships("u1", indirect=True))
    assert listed["complete"] is True
    assert [m["type"] for m in listed["memberships"]] == ["group", "role"]
    assert listed["memberships"][0]["kind"] == "security"


def _pages(fake: FakeGraph, path: str, *sizes: int, total: int | None = None) -> None:
    """Pages of users at `path`, linked by `@odata.nextLink`; the first says `total`."""
    first = 0
    for number, size in enumerate(sizes):
        key = f"GET {path}" if number == 0 else f"GET {path}?$skiptoken={number}"
        page: dict = {
            "value": [
                {"@odata.type": "#microsoft.graph.user", "id": f"u{n}", "displayName": f"n{n}"}
                for n in range(first, first + size)
            ]
        }
        if number == 0 and total is not None:
            page["@odata.count"] = total
        if number + 1 < len(sizes):
            page["@odata.nextLink"] = f"{fake.base}{path}?$skiptoken={number + 1}"
        fake.answers[key] = (200, page)
        first += size


def _member_pages(fake: FakeGraph, *sizes: int) -> None:
    _pages(fake, f"/groups/{GROUP_ID}/members", *sizes)


async def test_a_search_follows_the_pages_and_says_how_many_there_are(graph) -> None:
    _pages(graph, "/users", 100, 100, 100, total=300)
    listed = json.loads(await _entra(graph).find_users("a", limit=250))
    assert len(listed["users"]) == 250 and listed["complete"] is False
    assert listed["total"] == 300 and "of 300" in listed["note"]
    assert [r["query"].get("$top") for r in graph.requests] == ["100", None, None]
    assert all(r["consistency"] == "eventual" for r in graph.requests)


async def test_a_search_says_25_of_more_by_default(graph) -> None:
    _pages(graph, "/groups", 25, 25, total=50)
    listed = json.loads(await _entra(graph).find_groups("team"))
    assert len(listed["groups"]) == 25 and listed["complete"] is False
    assert "higher limit (at most 1000)" in listed["note"]


async def test_all_users_are_listed_page_after_page(graph) -> None:
    _pages(graph, "/users", 100, 100, 40, total=240)
    listed = json.loads(await _entra(graph).list_users())
    assert len(listed["users"]) == 240 and listed["complete"] is True
    query = graph.requests[0]["query"]
    assert "$filter" not in query and query["$orderby"] == "displayName"
    assert query["$count"] == "true" and graph.requests[0]["consistency"] == "eventual"


async def test_users_are_listed_by_department_and_kind(graph) -> None:
    graph.answers["GET /users"] = (200, {"value": [ADA]})
    await _entra(graph).list_users(department="R&D's", enabled=False, guests=True)
    assert graph.requests[0]["query"]["$filter"] == (
        "department eq 'R&D''s' and accountEnabled eq false and userType eq 'Guest'"
    )


async def test_a_listing_at_the_most_asks_to_narrow_it_down(graph, monkeypatch) -> None:
    monkeypatch.setitem(entra.SETTINGS, "max_listed", 150)
    _pages(graph, "/users", 100, 100, total=200)
    listed = json.loads(await _entra(graph).list_users(limit=5000))
    assert len(listed["users"]) == 150 and "narrow it down" in listed["note"]
    assert "higher limit" not in listed["note"]


@pytest.mark.parametrize(
    ("kind", "dynamic", "where"),
    [
        ("microsoft365", None, "groupTypes/any(c:c eq 'Unified')"),
        (
            "security",
            False,
            (
                "securityEnabled eq true and mailEnabled eq false and "
                "not groupTypes/any(c:c eq 'Unified') and "
                "not groupTypes/any(c:c eq 'DynamicMembership')"
            ),
        ),
        (
            "distribution",
            None,
            (
                "securityEnabled eq false and mailEnabled eq true and "
                "not groupTypes/any(c:c eq 'Unified')"
            ),
        ),
        (None, True, "groupTypes/any(c:c eq 'DynamicMembership')"),
    ],
)
async def test_groups_are_listed_by_kind(graph, kind, dynamic, where) -> None:
    graph.answers["GET /groups"] = (200, {"value": [TEAM]})
    listed = json.loads(await _entra(graph).list_groups(kind=kind, dynamic=dynamic))
    assert listed["groups"][0]["kind"] == "security"
    assert graph.requests[0]["query"]["$filter"] == where
    assert graph.requests[0]["consistency"] == "eventual"


async def test_sign_ins_follow_the_pages(graph) -> None:
    graph.answers["GET /users/u1"] = (200, ADA)
    _pages(graph, "/auditLogs/signIns", 100, 100)
    listed = json.loads(await _entra(graph).user_sign_ins("u1", limit=150))
    assert len(listed["sign_ins"]) == 150 and listed["complete"] is False


async def test_the_audit_log_says_when_it_is_all(graph) -> None:
    graph.answers["GET /auditLogs/directoryAudits"] = (
        200,
        {"value": [{"activityDisplayName": "Add member to group", "result": "success"}]},
    )
    listed = json.loads(await _entra(graph).audit_log())
    assert listed["complete"] is True and listed["changes"][0]["activity"] == "Add member to group"


async def test_members_are_listed_page_after_page(graph) -> None:
    graph.answers[f"GET /groups/{GROUP_ID}"] = (200, TEAM)
    _member_pages(graph, 100, 100, 7)
    listed = json.loads(await _entra(graph).group_members(GROUP_ID))
    assert len(listed["members"]) == 207 and listed["complete"] is True
    assert listed["members"][0] == {"id": "u0", "kind": "user", "name": "n0", "upn_or_mail": None}


async def test_members_beyond_the_limit_are_said_to_be_missing(graph) -> None:
    graph.answers[f"GET /groups/{GROUP_ID}"] = (200, TEAM)
    _member_pages(graph, 100, 100, 7)
    listed = json.loads(await _entra(graph).group_members(GROUP_ID, limit=150))
    assert len(listed["members"]) == 150 and listed["complete"] is False
    assert "there are more" in listed["note"]


async def test_a_next_page_on_another_host_gets_no_token(graph) -> None:
    graph.answers[f"GET /groups/{GROUP_ID}"] = (200, TEAM)
    graph.answers[f"GET /groups/{GROUP_ID}/members"] = (
        200,
        {"value": [], "@odata.nextLink": "https://elsewhere.example/steal"},
    )
    with pytest.raises(entra.GraphError, match="another address"):
        await _entra(graph).group_members(GROUP_ID)
    assert len(graph.requests) == 2


async def test_a_group_is_found_by_its_exact_name(graph) -> None:
    graph.answers["GET /groups"] = (200, {"value": [TEAM]})
    graph.answers[f"GET /groups/{GROUP_ID}/members"] = (200, {"value": [], "@odata.count": 12})
    group = json.loads(await _entra(graph).get_group("Team IT's"))
    assert graph.requests[0]["query"]["$filter"] == (
        "displayName eq 'Team IT''s' or mailNickname eq 'Team IT''s'"
    )
    assert group["group_id"] == GROUP_ID and group["members"] == 12


async def test_two_groups_with_one_name_ask_for_the_id(graph) -> None:
    graph.answers["GET /groups"] = (200, {"value": [TEAM, {**TEAM, "id": "other"}]})
    with pytest.raises(entra.GraphError, match="2 groups are named Team IT"):
        await _entra(graph).get_group("Team IT")


ROLES = {
    "value": [
        {"id": "r1", "displayName": "User Administrator"},
        {"id": "r2", "displayName": "Global Administrator"},
        {"id": "r3", "displayName": "Groups Administrator"},
    ]
}


async def test_role_holders_leave_out_empty_roles(graph) -> None:
    graph.answers["GET /directoryRoles"] = (200, ROLES)
    graph.answers["GET /directoryRoles/r2/members"] = (200, {"value": [ADA]})
    rows = json.loads(await _entra(graph).list_role_holders("admin"))
    assert rows == [
        {
            "role": "Global Administrator",
            "holders": [
                {"id": "u1", "kind": None, "name": "Ada Muster", "upn_or_mail": "ada@contoso.com"}
            ],
        }
    ]
    assert "$top" not in graph.requests[0]["query"]
    assert "$expand" not in graph.requests[0]["query"]


async def test_role_holders_are_read_past_twenty(graph) -> None:
    graph.answers["GET /directoryRoles"] = (200, ROLES)
    _pages(graph, "/directoryRoles/r2/members", 100, 30)
    rows = json.loads(await _entra(graph).list_role_holders("global"))
    assert len(rows[0]["holders"]) == 130 and "complete" not in rows[0]
    assert {r["key"] for r in graph.requests} == {
        "GET /directoryRoles",
        "GET /directoryRoles/r2/members",
    }


async def test_apps_show_the_secrets_running_out_first(graph) -> None:
    soon = (datetime.now(UTC) + timedelta(days=10, hours=1)).strftime("%Y-%m-%dT%H:%M:%S.1234567Z")
    late = (datetime.now(UTC) + timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%SZ")
    graph.answers["GET /applications"] = (
        200,
        {
            "value": [
                {
                    "id": "a1",
                    "appId": "c1",
                    "displayName": "ai-os",
                    "passwordCredentials": [{"displayName": "old", "endDateTime": late}],
                    "keyCredentials": [{"displayName": "cert", "endDateTime": soon}],
                }
            ]
        },
    )
    listed = json.loads(await _entra(graph).find_apps())
    (app,) = listed["apps"]
    assert [c["name"] for c in app["credentials"]] == ["cert", "old"]
    assert app["credentials"][0]["days_left"] == 10
    assert graph.requests[0]["consistency"] is None


async def test_a_refusal_names_the_role(graph) -> None:
    graph.answers["GET /auditLogs/directoryAudits"] = (
        403,
        {"error": {"message": "Insufficient privileges"}},
    )
    with pytest.raises(entra.GraphError, match="Entra role"):
        await _entra(graph).audit_log()


async def test_update_user_sends_only_the_given_fields(graph) -> None:
    graph.answers["GET /users/ada@contoso.com"] = (200, ADA)
    graph.answers["PATCH /users/u1"] = (204, {})
    changed = json.loads(
        await _entra(graph).update_user(
            "ada@contoso.com", job_title="CIO", mobile_phone="", account_enabled=False
        )
    )
    assert graph.requests[1]["body"] == {
        "jobTitle": "CIO",
        "mobilePhone": None,
        "accountEnabled": False,
    }
    assert changed["fields"] == ["accountEnabled", "jobTitle", "mobilePhone"]


async def test_update_user_without_fields_calls_nothing(graph) -> None:
    with pytest.raises(entra.GraphError, match="which fields"):
        await _entra(graph).update_user("u1")
    assert graph.requests == []


async def test_a_member_is_added_and_removed_by_reference(graph) -> None:
    graph.answers[f"GET /groups/{GROUP_ID}"] = (200, TEAM)
    graph.answers["GET /users/bob@contoso.com"] = (200, BOB)
    await _entra(graph).add_group_member(GROUP_ID, "bob@contoso.com")
    await _entra(graph).remove_group_member(GROUP_ID, "bob@contoso.com", as_owner=True)
    added = graph.requests[2]
    assert added["key"] == f"POST /groups/{GROUP_ID}/members/$ref"
    assert added["body"] == {"@odata.id": f"{entra.GRAPH}/directoryObjects/u2"}
    assert graph.requests[5]["key"] == f"DELETE /groups/{GROUP_ID}/owners/u2/$ref"


async def test_a_microsoft_365_group_is_created_with_its_owner(graph) -> None:
    graph.answers["GET /users/ada@contoso.com"] = (200, ADA)
    graph.answers["POST /groups"] = (201, {**TEAM, "groupTypes": ["Unified"]})
    created = json.loads(
        await _entra(graph).create_group(
            "Projekt Süd 2027", kind="microsoft365", owners=["ada@contoso.com"]
        )
    )
    body = graph.requests[1]["body"]
    assert body["mailNickname"] == "Projekt-Sd-2027"
    assert body["groupTypes"] == ["Unified"] and body["mailEnabled"] is True
    assert body["visibility"] == "Private"
    assert body["owners@odata.bind"] == [f"{entra.GRAPH}/users/u1"]
    assert created["kind"] == "microsoft365"


async def test_a_manager_is_set_and_removed(graph) -> None:
    graph.answers["GET /users/u1"] = (200, ADA)
    graph.answers["GET /users/u2"] = (200, BOB)
    await _entra(graph).set_manager("u1", "u2")
    await _entra(graph).set_manager("u1")
    assert graph.requests[2]["key"] == "PUT /users/u1/manager/$ref"
    assert graph.requests[2]["body"] == {"@odata.id": f"{entra.GRAPH}/users/u2"}
    assert graph.requests[4]["key"] == "DELETE /users/u1/manager/$ref"


async def _tools(settings: dict) -> list[str]:
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER)],
        env={"AIOS_CONNECTOR_SETTINGS": json.dumps(settings), "PATH": os.environ["PATH"]},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        return sorted(t.name for t in (await session.list_tools()).tools)


def test_a_temporary_password_has_every_kind_and_differs() -> None:
    passwords = {entra._temporary_password() for _ in range(50)}
    assert len(passwords) == 50
    for password in passwords:
        assert len(password) == 16
        assert all(any(c in kind for c in password) for kind in entra.PASSWORD_SETS)


async def test_a_user_is_created_with_a_temporary_password(graph) -> None:
    graph.answers["POST /users"] = (201, {**ADA, "accountEnabled": True})
    answer = json.loads(
        await _entra(graph).create_user(
            "Ada Muster", " ada@contoso.com ", department="IT", usage_location="CH", surname=" "
        )
    )
    body = graph.requests[0]["body"]
    password = body["passwordProfile"]["password"]
    assert body == {
        "accountEnabled": True,
        "displayName": "Ada Muster",
        "userPrincipalName": "ada@contoso.com",
        "mailNickname": "ada",
        "passwordProfile": {"password": password, "forceChangePasswordNextSignIn": True},
        "department": "IT",
        "usageLocation": "CH",
    }
    assert answer["temporary_password"] == password and answer["created"]["user_id"] == "u1"


async def test_a_user_without_a_domain_is_not_created(graph) -> None:
    with pytest.raises(entra.GraphError, match="name@domain"):
        await _entra(graph).create_user("Ada", "ada")
    assert graph.requests == []


async def test_a_user_is_deleted_and_restorable(graph) -> None:
    graph.answers["GET /users/bob@contoso.com"] = (200, BOB)
    graph.answers["GET /me"] = (200, ADA)
    graph.answers["DELETE /users/u2"] = (204, {})
    answer = json.loads(await _entra(graph).delete_user("bob@contoso.com"))
    assert answer["deleted"] == "Bob Beispiel" and answer["restorable_for_days"] == 30
    assert graph.requests[-1]["key"] == "DELETE /users/u2"


async def test_nobody_deletes_themselves(graph) -> None:
    graph.answers["GET /users/u1"] = (200, ADA)
    graph.answers["GET /me"] = (200, ADA)
    with pytest.raises(entra.GraphError, match="signed-in user"):
        await _entra(graph).delete_user("u1")
    assert all(r["key"].startswith("GET") for r in graph.requests)


async def test_a_synced_user_is_left_to_active_directory(graph) -> None:
    graph.answers["GET /users/u2"] = (200, {**BOB, "onPremisesSyncEnabled": True})
    for change in (_entra(graph).delete_user, _entra(graph).reset_password):
        with pytest.raises(entra.GraphError, match="on-premises"):
            await change("u2")
    assert all(r["key"] == "GET /users/u2" for r in graph.requests)


DELETED = "/directory/deletedItems/microsoft.graph.user"


async def test_deleted_users_are_listed_newest_first(graph) -> None:
    just = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    older = (datetime.now(UTC) - timedelta(days=20, hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    graph.answers[f"GET {DELETED}"] = (
        200,
        {
            "value": [
                {**ADA, "userPrincipalName": "u1ada@contoso.com", "deletedDateTime": older},
                {**BOB, "userPrincipalName": "u2bob@contoso.com", "deletedDateTime": just},
            ]
        },
    )
    listed = json.loads(await _entra(graph).list_deleted_users())
    assert [r["name"] for r in listed["deleted_users"]] == ["Bob Beispiel", "Ada Muster"]
    assert [r["days_left"] for r in listed["deleted_users"]] == [27, 9]
    only = json.loads(await _entra(graph).list_deleted_users("ADA@"))
    assert [r["user_id"] for r in only["deleted_users"]] == ["u1"]


async def test_a_deleted_user_is_restored_by_address(graph) -> None:
    graph.answers[f"GET {DELETED}"] = (
        200,
        {"value": [{**ADA, "userPrincipalName": "u1ada@contoso.com"}, BOB]},
    )
    graph.answers["POST /directory/deletedItems/u1/restore"] = (200, ADA)
    answer = json.loads(await _entra(graph).restore_user("ada@contoso.com"))
    assert answer["restored"]["user_id"] == "u1"


async def test_two_deleted_users_ask_for_the_id(graph) -> None:
    graph.answers[f"GET {DELETED}"] = (200, {"value": [ADA, {**ADA, "id": "u9"}]})
    with pytest.raises(entra.GraphError, match="2 deleted users match"):
        await _entra(graph).restore_user("Ada")


async def test_a_deleted_user_is_restored_by_id_without_a_lookup(graph) -> None:
    graph.answers[f"POST /directory/deletedItems/{GROUP_ID}/restore"] = (200, ADA)
    await _entra(graph).restore_user(GROUP_ID)
    assert [r["key"] for r in graph.requests] == [
        f"POST /directory/deletedItems/{GROUP_ID}/restore"
    ]


async def test_a_password_is_reset_to_a_temporary_one(graph) -> None:
    graph.answers["GET /users/bob@contoso.com"] = (200, BOB)
    graph.answers["GET /me"] = (200, ADA)
    graph.answers["PATCH /users/u2"] = (204, {})
    answer = json.loads(await _entra(graph).reset_password("bob@contoso.com"))
    sent = graph.requests[-1]["body"]["passwordProfile"]
    assert sent == {"password": answer["temporary_password"], "forceChangePasswordNextSignIn": True}
    assert answer["must_change_at_next_sign_in"] is True


async def test_nobody_resets_their_own_password_here(graph) -> None:
    graph.answers["GET /users/u1"] = (200, ADA)
    graph.answers["GET /me"] = (200, ADA)
    with pytest.raises(entra.GraphError, match="My Account"):
        await _entra(graph).reset_password("u1")
    assert all(r["key"].startswith("GET") for r in graph.requests)


async def test_read_only_offers_only_the_tools_that_read() -> None:
    assert await _tools({"read_only": True}) == sorted(entra.READING)
    assert await _tools({}) == sorted(entra.READING + entra.WRITING)


def test_every_change_is_approved() -> None:
    manifest = (SERVER.parent / "connector.yaml").read_text()
    for name in entra.WRITING:
        assert f"  - {name}\n" in manifest


async def test_the_agent_gets_the_reason_a_tool_failed() -> None:
    params = StdioServerParameters(
        command=sys.executable, args=[str(SERVER)], env={"PATH": os.environ["PATH"]}
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("whoami", {})
    assert result.is_error
    assert "not signed in" in result.content[0].text


def test_each_call_takes_the_token_ai_os_has_now(tmp_path) -> None:
    """ai-os rewrites the file with every renewal; a turn outlives its first token."""
    path = tmp_path / "token"
    client = entra.Graph("started", token_file=str(path))
    assert client._token == "started"  # no file yet: what the turn started with
    path.write_text("renewed")
    assert client._token == "renewed"
    path.write_text("renewed again")
    assert client._token == "renewed again"
