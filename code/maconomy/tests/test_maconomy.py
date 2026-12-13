"""The connector's own tests, against a fake Maconomy. Run them with ai-os's Python, in
the ai-os clone: `uv run pytest <config>/code/maconomy/tests`."""

import asyncio
import base64
import json
import os
import sys
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

SERVER = Path(__file__).parents[1] / "server.py"
sys.path.insert(0, str(SERVER.parent))

import server as maconomy  # noqa: E402

PROVIDER = {
    "authorizationEndpoint": "https://login.example/tenant/oauth2/authorize",
    "clientID": "maconomy-client",
    "redirectURI": "http://localhost/",
}
CONTAINERS = [
    {"name": "jobs", "search_fields": ["jobnumber", "jobname"], "list_fields": ["jobnumber"]},
    {"name": "timesheets"},
]
SPECS = {
    "jobs": {
        "filter": {"jobnumber": {"type": "string", "key": True}, "jobname": {"type": "string"}},
        "card": {
            "jobnumber": {"type": "string", "key": True, "title": "Job"},
            "jobname": {"type": "string", "title": "Name", "mandatory": True, "update": True},
            "budget": {"type": "amount"},
            "employeenumber4": {"type": "string", "update": True},
        },
    },
    "timesheets": {
        "filter": {"employeenumber": {"key": True}, "periodstart": {"key": True}},
        "card": {"employeenumber": {"key": True}, "periodstart": {"key": True}},
        "table": {"instancekey": {"key": True}, "hours": {"type": "real"}},
    },
    "api_currentemployee": {
        "card": {"employeenumber": {"key": True}, "name1": {}, "salary": {}},
    },
    "dplopportunityhome": {
        "filter": {"opportunitynumber": {"key": True}, "stage": {"type": "string"}},
        "card": {"opportunitynumber": {"key": True}, "stage": {"update": True}},
    },
}
CONTAINER_LIST = {
    "links": {
        "container:jobs": {"href": "https://x/api/containers/inst/jobs", "title": "Jobs"},
        "container:dplopportunityhome": {
            "href": "https://x/api/containers/inst/dplopportunityhome",
            "title": "Opportunities",
        },
        "container:payroll": {"href": "https://x/api/containers/inst/payroll"},
        "self": {"href": "https://x/api/containers/inst"},
    }
}


class FakeMaconomy:
    """Records each request and answers like Maconomy: specifications, a filter,
    instances that load a record, the log-in."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.answers: dict[str, tuple[int, dict, dict]] = {}
        self.records: dict[str, dict] = {}
        self.loaded: dict = {}
        self.updated: dict | None = None
        self.entra: dict[str, str] = {"rt-1": "rt-2", "rt-2": "rt-3"}
        """Microsoft's refresh tokens that work, and the one each renews to."""
        self.maconomy_ends_sessions = False
        self.renewals_without_id_token = False
        self.maconomy_takes_access_tokens = True
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._handle)
        self.server = TestServer(app)

    async def _handle(self, request: web.Request) -> web.Response:
        path = request.rel_url.raw_path
        if path == "/tenant/oauth2/token":
            return await self._token(request)
        body = await request.json() if request.can_read_body else None
        key = f"{request.method} {path}"
        self.requests.append(
            {
                "key": key,
                "body": body,
                "auth": request.headers.get("Authorization"),
                "mode": request.headers.get("Maconomy-Authentication"),
                "accept": request.headers.get("Accept"),
                "concurrency": request.headers.get("Maconomy-Concurrency-Control"),
            }
        )
        if key in self.answers:
            status, answer, headers = self.answers[key]
            return web.json_response(answer, status=status, headers=headers)
        if key == "GET /api/auth/inst":
            provider = {**PROVIDER, "tokenEndpoint": self.token_endpoint}
            return web.json_response(
                {"authentication": {"schemes": {"x-oidc-code": {}}, "openIDProviders": [provider]}}
            )
        if key == "GET /api/auth/inst/login":
            auth = request.headers.get("Authorization", "")
            if auth.startswith("X-OIDC-Code "):
                grant = base64.b64decode(auth.split(" ", 1)[1]).decode()
                if grant == "<https://ai-os.example/api/oauth/callback>:good":
                    return web.Response(status=204, headers={"Maconomy-Reconnect": "session-1"})
            if auth == "X-Reconnect session-1" and not self.maconomy_ends_sessions:
                return web.Response(status=204, headers={"Maconomy-Reconnect": "session-2"})
            takes_it = auth.startswith("Bearer at-") and self.maconomy_takes_access_tokens
            if auth.startswith("Bearer id-token-for-") or takes_it:
                return web.Response(status=204, headers={"Maconomy-Reconnect": "session-b"})
            return web.json_response({"errorMessage": "Domain login failed"}, status=401)
        parts = path.split("/")  # '', api, containers, inst, <container>, ...
        container = parts[4] if len(parts) > 4 else ""
        if parts[5:] == ["specification"]:
            panes = {p: {"fields": f} for p, f in SPECS[container].items()}
            return web.json_response({"panes": panes})
        if request.method == "POST" and parts[5:] == ["instances"]:
            return web.json_response(
                {"meta": {"containerName": container, "containerInstanceId": "inst-1"}},
                headers={"Maconomy-Concurrency-Control": '"cc-1"'},
            )
        if request.method == "POST" and parts[5:] == [
            "instances",
            "inst-1",
            "data",
            "panes",
            "card",
            "0",
        ]:
            self.updated = {**self.loaded, **(body or {}).get("data", {})}
            return web.json_response({"panes": {"card": {"records": [{"data": self.updated}]}}})
        if request.method == "POST" and parts[5:7] == ["instances", "inst-1"]:
            record = self.records.get(parts[7] if len(parts) > 7 else "")
            if record is not None:
                self.loaded = dict(
                    ((record.get("card") or {}).get("records") or [{}])[0].get("data") or {}
                )
                return web.json_response(
                    {"panes": record}, headers={"Maconomy-Concurrency-Control": '"cc-2"'}
                )
            if record is None:
                return web.json_response({"errorMessage": "No such record"}, status=404)
            return web.json_response({"panes": record})
        if request.method == "DELETE":
            return web.json_response({})
        return web.json_response({"errorMessage": f"no fake for {key}"}, status=404)

    @property
    def token_endpoint(self) -> str:
        # Maconomy publishes https; the fake runs on http, so tests swap it below.
        return str(self.server.make_url("/tenant/oauth2/token"))

    async def _token(self, request: web.Request) -> web.Response:
        form = dict(await request.post())
        self.requests.append({"key": "POST token", "body": form})
        if form.get("client_secret") != "s3cret":
            return web.json_response(
                {"error": "invalid_client", "error_description": "AADSTS7000215: bad secret"},
                status=401,
            )
        if form["grant_type"] == "authorization_code" and form.get("code") == "good":
            return web.json_response({"id_token": "id-token-for-code", "refresh_token": "rt-1"})
        renewed = self.entra.get(str(form.get("refresh_token")))
        if form["grant_type"] == "refresh_token" and renewed:
            if self.renewals_without_id_token:  # as v1 does, seen on arcon
                return web.json_response({"access_token": "at-for-rt", "refresh_token": renewed})
            return web.json_response({"id_token": "id-token-for-rt", "refresh_token": renewed})
        return web.json_response(
            {"error": "invalid_grant", "error_description": "AADSTS70008: expired\nTrace"},
            status=400,
        )

    def settings(self, **more: object) -> dict:
        return (
            maconomy.DEFAULTS
            | {
                "base_url": str(self.server.make_url("/api")),
                "shortname": "inst",
                "containers": CONTAINERS,
                "max_rows": 3,
            }
            | more
        )

    def sent(self, start: str) -> list[dict]:
        return [r for r in self.requests if r["key"].startswith(start)]


@pytest.fixture
async def fake(monkeypatch):  # type: ignore[no-untyped-def]
    server = FakeMaconomy()
    await server.server.start_server()
    real = maconomy.Entra.__init__

    def over_http(self, provider, secret):  # type: ignore[no-untyped-def]
        real(self, {**provider, "tokenEndpoint": "https://placeholder"}, secret)
        self._endpoint = provider["tokenEndpoint"]

    monkeypatch.setattr(maconomy.Entra, "__init__", over_http)
    yield server
    await server.server.close()


def _tools(fake: FakeMaconomy, token: str | None = "session-1", **more: object) -> maconomy.Tools:
    settings = fake.settings(**more)
    return maconomy.Tools(maconomy.Maconomy(settings, token), settings)


async def test_sign_in_names_maconomys_own_provider_without_pkce(fake) -> None:
    answer = await maconomy.sign_in("start", {"redirect_uri": "x"}, fake.settings())
    assert answer["authorization_endpoint"] == PROVIDER["authorizationEndpoint"]
    assert answer["client_id"] == "maconomy-client" and answer["pkce"] is False
    assert answer["scopes"] == ["openid"] and answer["params"] == {"response_mode": "query"}


async def test_maconomy_redeems_the_code_and_renews_the_session(fake) -> None:
    asked = {"code": "good", "redirect_uri": "https://ai-os.example/api/oauth/callback"}
    signed = await maconomy.sign_in("finish", asked, fake.settings(session_minutes=30))
    # No employee card to read: signed in all the same, without an account.
    assert signed == {"access_token": "session-1", "refresh_token": "session-1", "expires_in": 1800}
    assert fake.sent("GET /api/auth/inst/login")[-1]["mode"] == "X-Reconnect"
    renewed = await maconomy.sign_in("refresh", {"refresh_token": "session-1"}, fake.settings())
    assert renewed["access_token"] == "session-2"


async def test_the_sign_in_names_who_signed_in(fake) -> None:
    me = {"employeenumber": "1234", "name1": "Ada Lovelace", "salary": 1}
    fake.records["data;any"] = {"card": {"records": [{"data": me}]}}
    asked = {"code": "good", "redirect_uri": "https://ai-os.example/api/oauth/callback"}
    signed = await maconomy.sign_in("finish", asked, fake.settings())
    assert signed["account"] == {"name": "Ada Lovelace", "details": {"Employee": "1234"}}
    loaded = fake.sent("POST /api/containers/inst/api_currentemployee/instances/inst-1/data")
    assert loaded and fake.requests[-2]["auth"] == "X-Reconnect session-1"


async def test_a_missing_setting_is_named(fake) -> None:
    assert (
        "Installation is not set" in (await maconomy.check(fake.settings(shortname="")))["detail"]
    )
    no_address = await maconomy.check(fake.settings(base_url="http://example.com"))
    assert "API address is not set" in no_address["detail"]


async def test_a_refused_code_says_why_and_never_shows_the_code(fake) -> None:
    asked = {"code": "secret-code", "redirect_uri": "https://ai-os.example/api/oauth/callback"}
    with pytest.raises(maconomy.MaconomyError) as refused:
        await maconomy.sign_in("finish", asked, fake.settings())
    assert "Domain login failed" in str(refused.value)
    assert "secret-code" not in str(refused.value)


async def _run(settings: dict, *args: str, stdin: str) -> tuple[int, str, str]:
    """The server as ai-os starts it for a sign-in step; asynchronous, so the fake
    Maconomy in this event loop can answer it."""
    env = {"PATH": os.environ["PATH"], "AIOS_CONNECTOR_SETTINGS": json.dumps(settings)}
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(SERVER),
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out, err = await asyncio.wait_for(process.communicate(stdin.encode()), 30)
    return process.returncode or 0, out.decode(), err.decode()


async def test_the_sign_in_steps_read_stdin_and_print_one_line(fake) -> None:
    code, out, err = await _run(
        fake.settings(), "sign-in", "refresh", stdin=json.dumps({"refresh_token": "session-1"})
    )
    assert code == 0, err
    assert json.loads(out.strip().splitlines()[-1])["access_token"] == "session-2"
    code, _, err = await _run(
        fake.settings(), "sign-in", "refresh", stdin=json.dumps({"refresh_token": "expired"})
    )
    assert code != 0 and "Domain login failed" in err and "expired" not in err


async def test_a_plain_text_search_looks_in_the_search_fields_and_pages(fake) -> None:
    rows = [{"data": {"jobnumber": str(n), "jobname": f"Job {n}", "empty": ""}} for n in range(3)]
    fake.answers["POST /api/containers/inst/jobs/filter"] = (
        200,
        {"panes": {"filter": {"records": rows}}},
        {},
    )
    answer = json.loads(
        await _tools(fake).maconomy_search(
            "jobs", text="O'Brien", restriction="jobstatus = 1", order_by=["-jobnumber"], limit=50
        )
    )
    sent = fake.requests[-1]
    assert sent["auth"] == "X-Reconnect session-1"
    assert "containers+json" in sent["accept"] and "version=9.0" in sent["accept"]
    assert sent["body"] == {
        "fields": ["jobnumber"],
        "limit": 3,  # capped at max_rows
        "offset": 0,
        "restriction": (
            "(jobnumber like '*O''Brien*' or jobname like '*O''Brien*') and (jobstatus = 1)"
        ),
        "orderBy": [{"field": "jobnumber", "ascending": False}],
    }
    assert answer["count"] == 3 and answer["next_offset"] == 3
    assert answer["rows"][0] == {"jobnumber": "0", "jobname": "Job 0"}  # empty fields dropped


async def test_without_list_fields_a_search_shows_the_key_fields(fake) -> None:
    fake.answers["POST /api/containers/inst/timesheets/filter"] = (200, {"panes": {}}, {})
    await _tools(fake).maconomy_search("timesheets")
    assert fake.requests[-1]["body"]["fields"] == ["employeenumber", "periodstart"]


async def test_a_record_is_loaded_through_an_instance_and_the_instance_closed(fake) -> None:
    card = {"jobnumber": "10042", "jobname": "Digital Office", "budget": None}
    fake.records["data;jobnumber=10042"] = {"card": {"records": [{"data": card}]}}
    answer = json.loads(await _tools(fake).maconomy_get("jobs", "10042"))
    assert answer == {"card": {"jobnumber": "10042", "jobname": "Digital Office"}}
    opened, loaded, closed = (
        fake.sent("POST /api/containers/inst/jobs/instances")[0],
        fake.sent("POST /api/containers/inst/jobs/instances/inst-1/data")[0],
        fake.sent("DELETE /api/containers/inst/jobs/instances/inst-1")[0],
    )
    # Maconomy returns only the fields an instance names: every card field, by default.
    assert opened["body"] == {
        "panes": {"card": {"fields": ["jobnumber", "jobname", "budget", "employeenumber4"]}}
    }
    assert loaded["concurrency"] == '"cc-1"' and loaded["body"] == {}
    assert closed["concurrency"] is None  # Maconomy refuses one on a delete


async def test_a_record_with_several_keys_and_its_lines(fake) -> None:
    lines = [{"data": {"hours": n}} for n in range(5)]
    fake.records["data;employeenumber=7;periodstart=2026-11-30"] = {
        "card": {"records": [{"data": {"employeenumber": "7"}}]},
        "table": {"records": lines},
    }
    tools = _tools(fake)
    sheet = json.loads(
        await tools.maconomy_get(
            "timesheets", {"employeenumber": "7", "periodstart": "2026-11-30"}, ["card", "table"]
        )
    )
    assert len(sheet["table"]) == 3 and sheet["table_cut_off_at"] == 3
    with pytest.raises(maconomy.MaconomyError, match="missing"):
        await tools.maconomy_get("timesheets", "7")
    with pytest.raises(maconomy.MaconomyError, match="no pane 'lines'"):
        await tools.maconomy_get("jobs", "1", ["lines"])


async def test_the_instance_is_closed_even_when_the_record_is_missing(fake) -> None:
    with pytest.raises(maconomy.MaconomyError, match="No such record"):
        await _tools(fake).maconomy_get("jobs", "404")
    assert fake.sent("DELETE /api/containers/inst/jobs/instances/inst-1")


async def test_me_is_the_signed_in_employee_in_a_few_fields(fake) -> None:
    me = {"employeenumber": "1234", "name1": "Ada Lovelace", "salary": 1}
    fake.records["data;any"] = {"card": {"records": [{"data": me}]}}
    answer = json.loads(await _tools(fake).maconomy_me())
    assert answer == {"employeenumber": "1234", "name1": "Ada Lovelace"}
    opened = fake.sent("POST /api/containers/inst/api_currentemployee/instances")[0]
    assert opened["body"] == {"panes": {"card": {"fields": ["employeenumber", "name1"]}}}


async def test_describe_names_keys_types_titles_and_what_can_change(fake) -> None:
    described = json.loads(await _tools(fake).maconomy_describe("jobs", "card"))
    assert described == {
        "card": {
            "jobnumber": {"type": "string", "key": True, "title": "Job"},
            "jobname": {"type": "string", "title": "Name", "mandatory": True, "update": True},
            "budget": {"type": "amount"},
            "employeenumber4": {"type": "string", "update": True},
        }
    }


async def test_only_configured_containers_are_read(fake) -> None:
    with pytest.raises(maconomy.MaconomyError, match="jobs, timesheets"):
        await _tools(fake).maconomy_search("employees", text="x")
    with pytest.raises(maconomy.MaconomyError, match="not configured"):
        await _tools(fake).maconomy_get("employees", "1")
    assert fake.requests == []


async def test_maconomys_own_words_reach_the_agent(fake) -> None:
    fake.answers["POST /api/containers/inst/jobs/filter"] = (
        400,
        {"errorMessage": "Unknown field 'jobnam'"},
        {},
    )
    with pytest.raises(maconomy.MaconomyError, match="Unknown field 'jobnam'"):
        await _tools(fake).maconomy_search("jobs", restriction="jobnam = 'x'")
    fake.answers["POST /api/containers/inst/jobs/filter"] = (401, {}, {})
    with pytest.raises(maconomy.MaconomyError, match="sign in again"):
        await _tools(fake).maconomy_search("jobs")
    with pytest.raises(maconomy.MaconomyError, match="not signed in"):
        await _tools(fake, token=None).maconomy_search("jobs")


async def test_a_new_session_token_is_handed_on_outside_ai_os(fake) -> None:
    fake.answers["POST /api/containers/inst/jobs/filter"] = (
        200,
        {"panes": {"filter": {"records": []}}},
        {"Maconomy-Reconnect": "session-9"},
    )
    seen: list[str] = []
    settings = fake.settings()
    client = maconomy.Maconomy(settings, "session-1", on_renewed=seen.append)
    await maconomy.Tools(client, settings).maconomy_search("jobs")
    assert seen == ["session-9"] and client.token == "session-9"


async def test_check_says_whether_microsoft_sign_in_is_offered(fake) -> None:
    assert (await maconomy.check(fake.settings()))["ok"] is True
    assert (await maconomy.check(fake.settings(base_url="http://example.com")))["ok"] is False


def test_only_reading_tools_are_offered_unless_changes_are_allowed() -> None:
    assert maconomy.TOOLS == [
        "maconomy_me",
        "maconomy_containers",
        "maconomy_describe",
        "maconomy_search",
        "maconomy_get",
    ]
    assert maconomy.FINDING == ["maconomy_find_containers"]
    assert maconomy.WRITING == ["maconomy_update"]
    assert maconomy.DEFAULTS["read_only"] is True and maconomy.DEFAULTS["writable"] == []


def _job(fake: FakeMaconomy, deputy: str) -> None:
    card = {"jobnumber": "10042", "jobname": "Digital Office", "employeenumber4": deputy}
    fake.records["data;jobnumber=10042"] = {"card": {"records": [{"data": card}]}}


async def test_a_field_is_changed_with_the_version_maconomy_gave_on_loading(fake) -> None:
    _job(fake, "2000001")
    tools = _tools(fake, read_only=False, writable=["jobs"])
    answer = json.loads(
        await tools.maconomy_update(
            "jobs", "10042", {"employeenumber4": "1040012"}, {"employeenumber4": "2000001"}
        )
    )
    assert answer == {"changed": {"employeenumber4": "1040012"}, "record": {"jobnumber": "10042"}}
    opened = fake.sent("POST /api/containers/inst/jobs/instances")[0]
    assert opened["body"] == {"panes": {"card": {"fields": ["jobnumber", "employeenumber4"]}}}
    update = fake.sent("POST /api/containers/inst/jobs/instances/inst-1/data/panes/card/0")[0]
    assert update["body"] == {"data": {"employeenumber4": "1040012"}}
    assert update["concurrency"] == '"cc-2"'  # the one from loading, not from opening
    assert fake.sent("DELETE /api/containers/inst/jobs/instances/inst-1")


async def test_nothing_is_written_when_the_value_is_no_longer_what_was_read(fake) -> None:
    _job(fake, "1099999")  # somebody changed it since
    tools = _tools(fake, read_only=False, writable=["jobs"])
    with pytest.raises(maconomy.MaconomyError, match="no longer has what you read"):
        await tools.maconomy_update(
            "jobs", "10042", {"employeenumber4": "1040012"}, {"employeenumber4": "2000001"}
        )
    assert fake.updated is None
    assert fake.sent("DELETE /api/containers/inst/jobs/instances/inst-1")


async def test_only_allowed_containers_and_fields_maconomy_lets_change(fake) -> None:
    _job(fake, "2000001")
    tools = _tools(fake, read_only=False, writable=["jobs"])
    with pytest.raises(maconomy.MaconomyError, match="does not let these change: budget"):
        await tools.maconomy_update("jobs", "10042", {"budget": 1}, {"budget": 0})
    with pytest.raises(maconomy.MaconomyError, match="no card field nope"):
        await tools.maconomy_update("jobs", "10042", {"nope": 1}, {"nope": 0})
    with pytest.raises(maconomy.MaconomyError, match="read these first"):
        await tools.maconomy_update("jobs", "10042", {"jobname": "x"}, {})
    with pytest.raises(maconomy.MaconomyError, match="cannot be changed here"):
        await _tools(fake, read_only=False).maconomy_update(
            "jobs", "10042", {"jobname": "x"}, {"jobname": "y"}
        )
    assert fake.updated is None


def test_the_human_is_asked_old_and_new_and_spared_what_cannot_go_through() -> None:
    settings = maconomy.DEFAULTS | {"read_only": False, "writable": ["jobs"]}
    asked = maconomy.preflight(
        "maconomy_update",
        {
            "container": "jobs",
            "key": "10042",
            "changes": {"employeenumber4": "1040012", "jobname": "New"},
            "expected": {"employeenumber4": "2000001", "jobname": ""},
        },
        settings,
    )
    assert asked == {
        "ask": "Change jobs 10042 in Maconomy?\n"
        '- employeenumber4: "2000001" -> "1040012"\n'
        '- jobname: (empty) -> "New"'
    }
    no_old = {"container": "jobs", "key": "1", "changes": {"jobname": "x"}, "expected": {}}
    assert "read these first" in maconomy.preflight("maconomy_update", no_old, settings)["deny"]
    other = {**no_old, "container": "customercard", "expected": {"jobname": "y"}}
    assert "cannot be changed" in maconomy.preflight("maconomy_update", other, settings)["deny"]
    read_only = maconomy.DEFAULTS | {"writable": ["jobs"]}
    assert "deny" in maconomy.preflight(
        "maconomy_update", {**no_old, "expected": {"jobname": "y"}}, read_only
    )


CALLBACK = "https://ai-os.example/api/oauth/callback"


async def test_with_a_secret_the_code_is_redeemed_here_and_maconomy_takes_the_id_token(
    fake,
) -> None:
    asked = {"code": "good", "redirect_uri": CALLBACK}
    signed = await maconomy.sign_in("finish", asked, fake.settings(), "s3cret")
    assert signed["access_token"] == "session-b"
    assert json.loads(signed["refresh_token"]) == {"session": "session-b", "entra": "rt-1"}
    redeemed = fake.sent("POST token")[-1]["body"]
    assert redeemed["redirect_uri"] == CALLBACK and redeemed["resource"] == "maconomy-client"
    assert fake.sent("GET /api/auth/inst/login")[-1]["auth"] == "Bearer id-token-for-code"


async def test_a_live_session_is_renewed_without_asking_microsoft(fake) -> None:
    held = json.dumps({"session": "session-1", "entra": "rt-1"})
    renewed = await maconomy.sign_in("refresh", {"refresh_token": held}, fake.settings(), "s3cret")
    assert json.loads(renewed["refresh_token"]) == {"session": "session-2", "entra": "rt-1"}
    assert not fake.sent("POST token") and "note" not in renewed


async def test_a_session_maconomy_ended_is_opened_again_with_a_fresh_id_token(fake) -> None:
    fake.maconomy_ends_sessions = True
    held = json.dumps({"session": "session-1", "entra": "rt-1"})
    renewed = await maconomy.sign_in("refresh", {"refresh_token": held}, fake.settings(), "s3cret")
    assert renewed["access_token"] == "session-b"
    assert json.loads(renewed["refresh_token"]) == {"session": "session-b", "entra": "rt-2"}
    assert fake.sent("GET /api/auth/inst/login")[-1]["auth"] == "Bearer id-token-for-rt"
    assert "opened a new one with Microsoft" in renewed["note"]
    assert "Domain login failed" in renewed["note"] and "rt-" not in renewed["note"]


async def test_an_expired_microsoft_sign_in_says_why_and_never_shows_a_token(fake) -> None:
    fake.maconomy_ends_sessions = True
    held = json.dumps({"session": "session-1", "entra": "rt-dead"})
    with pytest.raises(maconomy.MaconomyError) as refused:
        await maconomy.sign_in("refresh", {"refresh_token": held}, fake.settings(), "s3cret")
    assert "invalid_grant" in str(refused.value) and "Trace" not in str(refused.value)
    assert "rt-dead" not in str(refused.value) and "session-1" not in str(refused.value)


async def test_without_a_secret_an_ended_session_needs_a_new_sign_in(fake) -> None:
    fake.maconomy_ends_sessions = True
    held = json.dumps({"session": "session-1", "entra": "rt-1"})
    with pytest.raises(maconomy.MaconomyError):
        await maconomy.sign_in("refresh", {"refresh_token": held}, fake.settings())
    assert not fake.sent("POST token")


async def test_an_unset_secret_variable_counts_as_none(monkeypatch) -> None:
    monkeypatch.setenv("MACONOMY_CLIENT_SECRET", "${MACONOMY_CLIENT_SECRET}")
    assert maconomy.client_secret() is None
    monkeypatch.setenv("MACONOMY_CLIENT_SECRET", "s3cret")
    assert maconomy.client_secret() == "s3cret"


async def _offered(**more: object) -> list[str]:
    settings = maconomy.DEFAULTS | {"base_url": "https://x", "shortname": "i"} | more
    tools = maconomy.Tools(maconomy.Maconomy(settings, None), settings)
    return sorted(t.name for t in await maconomy.server(tools, settings).list_tools())


async def test_finding_containers_is_offered_only_with_any_container() -> None:
    assert "maconomy_find_containers" not in await _offered()
    assert "maconomy_find_containers" in await _offered(all_containers=True)


async def test_with_any_container_an_unlisted_one_is_read_by_its_keys(fake) -> None:
    fake.answers["POST /api/containers/inst/dplopportunityhome/filter"] = (
        200,
        {"panes": {"filter": {"records": [{"data": {"opportunitynumber": "O-7"}}]}}},
        {},
    )
    tools = _tools(fake, all_containers=True)
    found = json.loads(await tools.maconomy_search("dplopportunityhome", text="7"))
    assert found["rows"] == [{"opportunitynumber": "O-7"}]
    sent = fake.sent("POST /api/containers/inst/dplopportunityhome/filter")[0]["body"]
    assert sent["fields"] == ["opportunitynumber"]
    assert sent["restriction"] == "(opportunitynumber like '*7*')"
    listed = json.loads(await tools.maconomy_containers())
    assert [c["name"] for c in listed["containers"]] == ["jobs", "timesheets"]
    assert listed["more_with"] == "maconomy_find_containers"


async def test_hidden_containers_are_never_read_listed_or_found(fake) -> None:
    fake.answers["GET /api/containers/inst"] = (200, CONTAINER_LIST, {})
    tools = _tools(fake, all_containers=True, hidden_containers=["Payroll", "timesheets"])
    for name in ("payroll", "timesheets"):
        with pytest.raises(maconomy.MaconomyError, match="cannot be read"):
            await tools.maconomy_search(name)
    listed = json.loads(await tools.maconomy_containers())
    assert [c["name"] for c in listed["containers"]] == ["jobs"]
    found = json.loads(await tools.maconomy_find_containers())
    assert [c["name"] for c in found["containers"]] == ["dplopportunityhome", "jobs"]
    assert not fake.sent("POST /api/containers/inst/payroll")


async def test_find_containers_matches_name_or_title_words(fake) -> None:
    fake.answers["GET /api/containers/inst"] = (200, CONTAINER_LIST, {})
    tools = _tools(fake, all_containers=True)
    found = json.loads(await tools.maconomy_find_containers("OPPORTUN"))
    assert found == {
        "containers": [{"name": "dplopportunityhome", "title": "Opportunities"}],
        "count": 1,
        "of": 3,
    }
    with pytest.raises(maconomy.MaconomyError, match="only the containers"):
        await _tools(fake).maconomy_find_containers()


def test_container_names_are_read_from_any_shape_of_answer() -> None:
    names = maconomy.container_names
    assert names({"containers": ["jobs", "timesheets"]}, "inst") == {"jobs": "", "timesheets": ""}
    assert names(
        {"containers": [{"name": "jobs", "title": "Jobs"}, {"containerName": "x"}]}, "inst"
    ) == {"jobs": "Jobs", "x": ""}
    assert names(CONTAINER_LIST, "inst") == {
        "jobs": "Jobs",
        "dplopportunityhome": "Opportunities",
        "payroll": "",
    }
    assert names({"links": {"self": {"href": "/containers/inst"}}}, "inst") == {}
    # links that go deeper, are templates, or name the installation in another case
    assert names(
        {
            "absencecalendarlines": {
                "href": "https://x/containers/inst/absencecalendarlines/specification"
            },
            "jobs": {"links": [{"rel": "x", "href": "/containers/INST/jobs{?fields}"}]},
        },
        "inst",
    ) == {"absencecalendarlines": "", "jobs": ""}
    assert names({"links": {"container:opportunities": {"title": "Opportunities"}}}, "inst") == {
        "opportunities": "Opportunities"
    }
    # Maconomy 23: containerNames, some names not plain, and links beside it
    answer = {
        "containerNames": ["absencecalendarlines", "api_opportunitybudgets", "opportunities"]
        + ["odd-name.v2"],
        "links": {"self": {"href": "https://x/containers/inst", "rel": "self"}},
    }
    assert set(names(answer, "inst")) == {
        "absencecalendarlines",
        "api_opportunitybudgets",
        "opportunities",
        "odd-name.v2",
    }
    many = {"list": [f"c{i}" for i in range(30)] + ["odd-name"]}
    assert len(names(many, "inst")) == 31
    # a list of plain names under any key, or names in one string
    assert names(
        {"meta": {"x": 1}, "containerNames": ["jobs", "api_opportunitybudgets"]}, "inst"
    ) == {
        "jobs": "",
        "api_opportunitybudgets": "",
    }
    assert names({"names": "jobs,opportunities\ntimesheets"}, "inst") == {
        "jobs": "",
        "opportunities": "",
        "timesheets": "",
    }
    assert names({"error": "Access denied"}, "inst") == {}
    # nothing else to go by: the answer's own keys
    assert names({"absencecalendarlines": {}, "opportunities": {"x": 1}}, "inst") == {
        "absencecalendarlines": "",
        "opportunities": "",
    }
    assert names({"containers": {"jobs": {}, "timesheets": {"x": 1}}}, "inst") == {
        "jobs": "",
        "timesheets": "",
    }


async def test_a_bare_list_answer_is_kept(fake) -> None:
    fake.answers["GET /api/containers/inst"] = (200, ["jobs", "dplopportunityhome"], {})  # type: ignore[assignment]
    found = json.loads(await _tools(fake, all_containers=True).maconomy_find_containers())
    assert found["count"] == 2


def test_an_unreadable_answer_is_told_by_its_shape() -> None:
    shape = maconomy._shape({"meta": {"n": 3}, "data": [{"x": "a" * 50}]})
    assert shape == "{'meta': {'n': int}, 'data': [1 × {'x': str('" + "a" * 40 + "'…)}]}"


async def test_find_containers_filters_maconomys_container_names(fake) -> None:
    fake.answers["GET /api/containers/inst"] = (
        200,
        {"containerNames": ["jobs", "opportunities", "api_opportunitybudgets"], "links": {}},
        {},
    )
    found = json.loads(
        await _tools(fake, all_containers=True).maconomy_find_containers("opportunit")
    )
    assert [c["name"] for c in found["containers"]] == ["api_opportunitybudgets", "opportunities"]
    assert found["of"] == 3


async def test_a_renewal_without_an_id_token_logs_in_with_the_access_token(fake) -> None:
    fake.maconomy_ends_sessions = True
    fake.renewals_without_id_token = True
    held = json.dumps({"session": "session-1", "entra": "rt-1"})
    renewed = await maconomy.sign_in("refresh", {"refresh_token": held}, fake.settings(), "s3cret")
    assert renewed["access_token"] == "session-b"
    assert fake.sent("POST token")[-1]["body"]["scope"] == "openid"
    assert fake.sent("GET /api/auth/inst/login")[-1]["auth"] == "Bearer at-for-rt"


async def test_maconomys_refusal_of_every_token_is_passed_on(fake) -> None:
    fake.maconomy_ends_sessions = True
    fake.renewals_without_id_token = True
    fake.maconomy_takes_access_tokens = False
    held = json.dumps({"session": "session-1", "entra": "rt-1"})
    with pytest.raises(maconomy.MaconomyError) as refused:
        await maconomy.sign_in("refresh", {"refresh_token": held}, fake.settings(), "s3cret")
    assert "Domain login failed" in str(refused.value) and "at-for-rt" not in str(refused.value)
