"""The connector's own tests, against a fake Graph. Run them with ai-os's Python, in
the ai-os clone: `uv run pytest <config>/code/graph/tests`."""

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

FOLDER = Path(__file__).parents[1]
sys.path.insert(0, str(FOLDER))

from graph_client import GraphClient  # noqa: E402
from graph_error import GraphError  # noqa: E402
from graph_settings import GraphSettings  # noqa: E402
from graph_tools import GraphTools  # noqa: E402
from token_source import TokenSource  # noqa: E402

ADA = {"id": "u1", "displayName": "Ada Muster"}
BOB = {"id": "u2", "displayName": "Bob Beispiel"}


class FakeGraph:
    """Records each request and answers from `answers`, keyed by method and raw path
    (with the query, when an answer is keyed so, else without). An answer is
    (status, body) or (status, body, headers); a bytes body is sent as it is."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.answers: dict[str, tuple] = {}
        self.queue: dict[str, list[tuple]] = {}
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._handle)
        self.server = TestServer(app)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        key = f"{request.method} {request.rel_url.raw_path}"
        self.requests.append(
            {
                "key": key,
                "path": request.rel_url.path,
                "query": dict(request.query),
                "body": json.loads(raw) if raw else None,
                "auth": request.headers.get("Authorization"),
                "consistency": request.headers.get("ConsistencyLevel"),
            }
        )
        with_query = f"{request.method} {request.rel_url.raw_path_qs}"
        if self.queue.get(key):
            answer = self.queue[key].pop(0)
        else:
            answer = self.answers.get(with_query) or self.answers.get(key, (200, {}))
        status, body, headers = (*answer, {})[:3]
        if status == 204:
            return web.Response(status=204)
        if isinstance(body, bytes):
            return web.Response(status=status, body=body, headers=headers)
        return web.json_response(body, status=status, headers=headers)

    @property
    def base(self) -> str:
        return str(self.server.make_url("")).rstrip("/")


@pytest.fixture
async def graph():  # type: ignore[no-untyped-def]
    fake = FakeGraph()
    await fake.server.start_server()
    yield fake
    await fake.server.close()


def _tools(
    fake: FakeGraph, token: str | None = "tok", token_file: str | None = None, **settings
) -> GraphTools:
    tokens = TokenSource(token, token_file)
    return GraphTools(GraphClient(tokens, fake.base), tokens, GraphSettings(**settings))


def _jwt(claims: dict) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.sig"


async def test_without_a_sign_in_nothing_is_called(graph) -> None:
    with pytest.raises(GraphError, match="not signed in"):
        await _tools(graph, token=None).graph_get("/me")
    assert graph.requests == []


async def test_a_get_goes_to_the_version_with_the_token(graph) -> None:
    graph.answers["GET /v1.0/me"] = (200, {"@odata.context": "x", **ADA})
    answer = json.loads(await _tools(graph).graph_get("me", params={"$select": "id"}))
    assert answer == ADA
    assert graph.requests[0]["auth"] == "Bearer tok"
    assert graph.requests[0]["query"] == {"$select": "id"}


async def test_a_full_address_and_its_version_and_query_are_taken_apart(graph) -> None:
    graph.answers["GET /beta/users"] = (200, {"value": [ADA]})
    await _tools(graph).graph_get(
        f"{graph.base}/beta/users?$filter=department eq 'IT'&$top=5",
        params={"$top": "7"},
    )
    request = graph.requests[0]
    assert request["path"] == "/beta/users"
    assert request["query"] == {"$filter": "department eq 'IT'", "$top": "7"}


async def test_graph_paths_with_functions_and_drive_paths_pass(graph) -> None:
    await _tools(graph).graph_get("/reports/getOffice365ActiveUserDetail(period='D7')")
    await _tools(graph).graph_get("/me/drive/root:/Ordner A/x.txt:")
    assert graph.requests[0]["path"] == "/v1.0/reports/getOffice365ActiveUserDetail(period='D7')"
    assert graph.requests[1]["path"] == "/v1.0/me/drive/root:/Ordner A/x.txt:"


@pytest.mark.parametrize(
    "path",
    [
        "https://evil.example.com/v1.0/me",
        "//evil.example.com/me",
        "/users/../../x",
        "/users/%2e%2e/x",
        "/me\r\nHost: x",
        "/me#frag",
        "/v1.0/",
        "",
    ],
)
async def test_anything_but_a_graph_path_is_refused_before_a_call(graph, path) -> None:
    with pytest.raises(GraphError):
        await _tools(graph).graph_get(path)
    assert graph.requests == []


async def test_beta_can_be_switched_off(graph) -> None:
    with pytest.raises(GraphError, match="beta"):
        await _tools(graph, allow_beta=False).graph_get("/beta/me")
    with pytest.raises(GraphError, match="beta"):
        await _tools(graph, allow_beta=False).graph_get("/me", version="beta")
    assert graph.requests == []


async def test_a_collection_is_followed_page_by_page_up_to_the_limit(graph) -> None:
    graph.answers["GET /v1.0/users"] = (
        200,
        {
            "value": [ADA],
            "@odata.count": 3,
            "@odata.nextLink": f"{graph.base}/v1.0/users?$skiptoken=a",
        },
    )
    graph.answers["GET /v1.0/users?$skiptoken=a"] = (
        200,
        {"value": [BOB], "@odata.nextLink": f"{graph.base}/v1.0/users?$skiptoken=b"},
    )
    answer = json.loads(await _tools(graph).graph_get("/users", limit=2, eventual=True))
    assert answer["value"] == [ADA, BOB]
    assert answer["complete"] is False
    assert answer["count"] == 3
    assert "only the first 2 of 3" in answer["note"]
    assert len(graph.requests) == 2
    assert all(r["consistency"] == "eventual" for r in graph.requests)


async def test_a_whole_collection_says_complete(graph) -> None:
    graph.answers["GET /v1.0/groups"] = (200, {"value": [ADA, BOB]})
    answer = json.loads(await _tools(graph).graph_get("/groups"))
    assert answer == {"value": [ADA, BOB], "complete": True}
    assert graph.requests[0]["consistency"] is None


async def test_a_next_page_link_to_another_host_is_refused(graph) -> None:
    graph.answers["GET /v1.0/users"] = (
        200,
        {"value": [ADA], "@odata.nextLink": "https://evil.example.com/v1.0/users?x"},
    )
    with pytest.raises(GraphError, match="another address"):
        await _tools(graph).graph_get("/users", limit=5)


async def test_a_change_sends_its_body_and_gives_the_status(graph) -> None:
    graph.answers["PATCH /v1.0/users/u1"] = (204, {})
    answer = json.loads(
        await _tools(graph).graph_request("PATCH", "/users/u1", {"jobTitle": "CTO"})
    )
    assert answer == {"status": 204}
    assert graph.requests[0]["body"] == {"jobTitle": "CTO"}


async def test_a_background_operation_gives_its_location(graph) -> None:
    graph.answers["POST /v1.0/teams"] = (202, {}, {"Location": "/teams('t1')/operations('o1')"})
    answer = json.loads(await _tools(graph).graph_request("POST", "/teams", {"displayName": "X"}))
    assert answer["status"] == 202
    assert answer["location"] == "/teams('t1')/operations('o1')"


async def test_a_refusal_names_graphs_code_and_the_reason_for_a_403(graph) -> None:
    graph.answers["GET /v1.0/auditLogs/signIns"] = (
        403,
        {"error": {"code": "Authorization_RequestDenied", "message": "Insufficient privileges"}},
    )
    with pytest.raises(GraphError) as refused:
        await _tools(graph).graph_get("/auditLogs/signIns")
    text = str(refused.value)
    assert "403: Authorization_RequestDenied: Insufficient privileges" in text
    assert "whoami" in text


async def test_a_401_asks_to_sign_in_again(graph) -> None:
    graph.answers["GET /v1.0/me"] = (401, {"error": {"code": "InvalidAuthenticationToken"}})
    with pytest.raises(GraphError, match="sign in again"):
        await _tools(graph).graph_get("/me")


async def test_a_throttled_call_is_tried_again_when_the_wait_is_short(graph) -> None:
    graph.queue["GET /v1.0/me"] = [(429, {}, {"Retry-After": "0"}), (200, ADA)]
    answer = json.loads(await _tools(graph).graph_get("/me"))
    assert answer == ADA
    assert len(graph.requests) == 2


async def test_a_long_wait_is_not_waited_for(graph) -> None:
    graph.answers["GET /v1.0/me"] = (
        429,
        {"error": {"message": "slow down"}},
        {"Retry-After": "120"},
    )
    with pytest.raises(GraphError, match="429"):
        await _tools(graph).graph_get("/me")
    assert len(graph.requests) == 1


async def test_the_token_file_is_read_before_every_call(graph, tmp_path) -> None:
    file = tmp_path / "token"
    file.write_text("first\n")
    tools = _tools(graph, token="started", token_file=str(file))
    await tools.graph_get("/me")
    file.write_text("renewed")
    await tools.graph_get("/me")
    assert [r["auth"] for r in graph.requests] == ["Bearer first", "Bearer renewed"]


async def test_a_long_collection_is_cut_to_the_size_limit_and_says_so(graph) -> None:
    rows = [{"id": str(i), "displayName": "x" * 200} for i in range(50)]
    graph.answers["GET /v1.0/users"] = (200, {"value": rows})
    text = await _tools(graph, max_chars=2000, max_results=50).graph_get("/users")
    answer = json.loads(text)
    assert len(text) <= 2000
    assert 0 < len(answer["value"]) < 50
    assert answer["complete"] is False
    assert "$select" in answer["note"]


async def test_a_long_object_is_cut_as_text(graph) -> None:
    graph.answers["GET /v1.0/me"] = (200, {"notes": "y" * 5000})
    answer = json.loads(await _tools(graph, max_chars=1000).graph_get("/me"))
    assert answer["truncated"] is True
    assert len(answer["text"]) == 1000


async def test_text_is_returned_and_binary_only_described(graph) -> None:
    graph.answers["GET /v1.0/me/drive/items/a/content"] = (
        200,
        b"id,name\n1,Ada\n",
        {"Content-Type": "text/csv"},
    )
    graph.answers["GET /v1.0/me/photo/$value"] = (
        200,
        b"\x89PNG\x00\x01",
        {"Content-Type": "image/png"},
    )
    text = json.loads(await _tools(graph).graph_get("/me/drive/items/a/content"))
    photo = json.loads(await _tools(graph).graph_get("/me/photo/$value"))
    assert text == {"content_type": "text/csv", "text": "id,name\n1,Ada\n"}
    assert photo["bytes"] == 6
    assert "not returned" in photo["note"]


async def test_whoami_gives_the_user_and_the_tokens_scopes(graph) -> None:
    graph.answers["GET /v1.0/me"] = (200, ADA)
    token = _jwt({"tid": "t-1", "scp": "User.Read Group.Read.All", "exp": 0})
    answer = json.loads(await _tools(graph, token=token).whoami())
    assert answer["user"] == ADA
    assert answer["tenant_id"] == "t-1"
    assert answer["scopes"] == ["Group.Read.All", "User.Read"]
    assert answer["token_expires"].startswith("1970-01-01")


async def _listed_tools(settings: dict) -> list[str]:
    env = {
        **os.environ,
        "AIOS_ACCESS_TOKEN": "tok",
        "AIOS_CONNECTOR_SETTINGS": json.dumps(settings),
    }
    params = StdioServerParameters(
        command=sys.executable, args=[str(FOLDER / "server.py")], env=env
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        return sorted(t.name for t in (await session.list_tools()).tools)


async def test_the_server_offers_all_three_tools() -> None:
    assert await _listed_tools({}) == ["graph_get", "graph_request", "whoami"]


async def test_read_only_offers_no_change() -> None:
    assert await _listed_tools({"read_only": True}) == ["graph_get", "whoami"]
