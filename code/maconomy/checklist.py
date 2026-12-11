"""First-run checklist: what is true of this Maconomy installation, checked live.

    python3 local_login.py login      once, if no session is saved
    python3 checklist.py              prints one JSON report

It goes through the connector's own tools with the saved session and changes
nothing. It prints the shape of the answers (field names, counts, yes or no), never
record contents, tokens or codes, so the report can be shared.
"""

import asyncio
import json
from typing import Any

from local_login import TokenStore
from server import Maconomy, MaconomyError, Tools, container_names, load_settings


async def _container(tools: Tools, c: dict[str, Any]) -> dict[str, Any]:
    name = c["name"]
    report: dict[str, Any] = {"name": name}
    try:
        spec = await tools._spec(name)
    except MaconomyError as exc:
        return {**report, "specification": f"failed: {exc}"}
    report["panes"] = {pane: len(fields) for pane, fields in spec.items()}
    report["keys"] = keys = await tools._keys(name)
    searchable = set(spec.get("filter") or {})
    for kind in ("search_fields", "list_fields"):
        report[f"{kind}_unknown"] = [f for f in c.get(kind) or [] if f not in searchable]

    first: dict[str, Any] = {}
    try:
        found = json.loads(await tools.maconomy_search(name, limit=2))
        report["search"] = {
            "rows": found["count"],
            "row_fields": sorted(found["rows"][0]) if found["rows"] else [],
        }
        first = found["rows"][0] if found["rows"] else {}
    except MaconomyError as exc:
        report["search"] = f"failed: {exc}"
    try:
        found = json.loads(await tools.maconomy_search(name, text="a", limit=2))
        report["text_search"] = f"works ({found['count']} rows)"
    except MaconomyError as exc:
        report["text_search"] = f"failed: {exc}"
    if keys:
        try:
            await tools.maconomy_search(name, order_by=[f"-{keys[0]}"], limit=2)
            report["descending_order"] = "works"
        except MaconomyError as exc:
            report["descending_order"] = f"failed: {exc}"

    if first and all(k in first for k in keys):
        panes = [p for p in ("card", "table") if p in spec]
        try:
            record = json.loads(await tools.maconomy_get(name, {k: first[k] for k in keys}, panes))
            report["get"] = {
                p: (len(v) if isinstance(v, (dict, list)) else v) for p, v in record.items()
            }
        except MaconomyError as exc:
            report["get"] = f"failed: {exc}"
    else:
        report["get"] = "skipped: no row to read"
    return report


async def main() -> None:
    settings = load_settings()
    store = TokenStore(settings)
    token = store.get()
    plain = Maconomy(settings, None)
    info = await plain.auth_info()
    report: dict[str, Any] = {
        "auth": {
            "schemes": sorted((info.get("schemes") or {}).keys()),
            "openid_providers": len(info.get("openIDProviders") or []),
            "oauth_configurations": len(info.get("oauthConfigurations") or []),
        }
    }
    if not token:
        print(json.dumps({**report, "session": "none saved: run local_login.py login"}, indent=2))
        return

    # Does a reconnect log-in hand out a new token, and does the old one still work?
    renewed = await plain.login(f"X-Reconnect {token}")
    rotated = renewed != token
    report["session"] = {"reconnect_login": "works", "reconnect_gives_new_token": rotated}
    if rotated:
        store.put(renewed)
        try:
            await Maconomy(settings, None).login(f"X-Reconnect {token}")
            report["session"]["old_token_still_valid"] = True
        except MaconomyError:
            report["session"]["old_token_still_valid"] = False
    seen: list[str] = []

    def renewed_by_call(new: str) -> None:
        seen.append(new)
        store.put(new)

    tools = Tools(Maconomy(settings, renewed, on_renewed=renewed_by_call), settings)
    try:
        me = json.loads(await tools.maconomy_me())
        report["me"] = sorted(me) if isinstance(me, dict) else me
    except MaconomyError as exc:
        report["me"] = f"failed: {exc}"
    report["containers"] = [await _container(tools, c) for c in settings["containers"]]
    try:  # how GET /containers/<installation> answers, for maconomy_find_containers
        url = f"{tools._maconomy.base}/containers/{tools._maconomy.shortname}"
        listing, _ = await tools._maconomy.call("GET", url)
        report["container_list"] = {
            "answer_keys": sorted(listing),
            "names_found": len(container_names(listing, tools._maconomy.shortname)),
        }
    except MaconomyError as exc:
        report["container_list"] = f"failed: {exc}"
    report["session"]["calls_that_handed_out_a_new_token"] = len(seen)
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except MaconomyError as exc:
        raise SystemExit(str(exc)) from None
