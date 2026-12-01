"""Signing in to Maconomy outside ai-os (Claude Code, Claude Desktop, the checklist).

    python3 local_login.py login     Microsoft sign-in in the browser, session saved
    python3 local_login.py status    whether a session is saved, and whether it works
    python3 local_login.py logout    ends the Maconomy session and forgets it

Settings come from the JSON file named by MACONOMY_SETTINGS (see README). The
browser comes back to the redirect URI Maconomy publishes (http://localhost/ by
default), caught on port 80; on macOS a normal user may open port 80 only on all
interfaces, so the single-use `state` is what tells this sign-in's return from any
other request. If the port cannot be opened, paste the address the browser lands on.

The session (Maconomy's reconnect token) is kept in the system keychain when the
`keyring` package is there, otherwise in a file only the owner can read. It is never
printed.
"""

import asyncio
import contextlib
import http.server
import json
import os
import secrets
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlparse

from server import Maconomy, MaconomyError, load_settings, oidc_authorization

SERVICE = "maconomy-mcp"


class TokenStore:
    """The saved Maconomy session of one installation."""

    def __init__(self, settings: dict[str, Any]) -> None:
        self._account = f"{settings['base_url']}|{settings['shortname']}"
        name = "".join(c if c.isalnum() else "_" for c in str(settings["shortname"]))
        self._file = Path.home() / ".config" / SERVICE / f"{name or 'default'}.token"
        try:
            import keyring  # type: ignore[import-not-found]

            self._keyring: Any = keyring
        except ImportError:
            self._keyring = None

    @property
    def where(self) -> str:
        return "the system keychain" if self._keyring else str(self._file)

    def get(self) -> str | None:
        if self._keyring:
            return self._keyring.get_password(SERVICE, self._account)
        return self._file.read_text().strip() if self._file.exists() else None

    def put(self, token: str) -> None:
        if self._keyring:
            self._keyring.set_password(SERVICE, self._account, token)
            return
        self._file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token)
        os.chmod(self._file, 0o600)

    def forget(self) -> None:
        if self._keyring:
            with contextlib.suppress(Exception):  # nothing saved is fine
                self._keyring.delete_password(SERVICE, self._account)
        self._file.unlink(missing_ok=True)


def browser_code(provider: dict[str, Any]) -> tuple[str, str]:
    """Signs in with Microsoft in the browser; returns (redirect_uri, code)."""
    redirect_uri = provider["redirectURI"]
    state = secrets.token_urlsafe(16)
    query = {
        "client_id": provider["clientID"],
        "scope": "openid",
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "state": state,
    }
    url = provider["authorizationEndpoint"] + "?" + urlencode(query, quote_via=quote)
    result: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            if asked.get("state") == state:
                result.update(asked)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Signed in to Maconomy. You can close this tab.")

        def log_message(self, *args: Any) -> None:  # the query holds the code
            pass

    parsed = urlparse(redirect_uri)
    server = None
    if parsed.hostname in ("localhost", "127.0.0.1"):
        for host in ("127.0.0.1", "0.0.0.0"):
            try:
                server = http.server.HTTPServer((host, parsed.port or 80), Handler)
                break
            except OSError:
                continue
    print("Opening Microsoft sign-in in your browser. If it does not open, visit:")
    print(url)
    webbrowser.open(url)
    if server is not None:
        server.timeout = 5
        deadline = time.time() + 300
        while not result and time.time() < deadline:
            server.handle_request()
        server.server_close()
    else:
        print(f"(could not listen on {redirect_uri})")
        pasted = input("After signing in, paste the address the browser lands on: ").strip()
        asked = {k: v[0] for k, v in parse_qs(urlparse(pasted).query).items()}
        if asked.get("state") == state:
            result.update(asked)
    if "error" in result:
        reason = result.get("error_description") or result["error"]
        raise MaconomyError(f"Microsoft refused: {reason}")
    if "code" not in result:
        raise MaconomyError("no sign-in came back (timed out, or the state did not match)")
    return redirect_uri, result["code"]


async def login(settings: dict[str, Any]) -> str:
    maconomy = Maconomy(settings, None)
    info = await maconomy.auth_info()
    providers = info.get("openIDProviders") or []
    if not providers:
        raise MaconomyError("this installation offers no OpenID (Microsoft) sign-in")
    redirect_uri, code = browser_code(providers[0])
    return await maconomy.login(oidc_authorization(redirect_uri, code))


def main() -> None:
    settings = load_settings()
    store = TokenStore(settings)
    command = sys.argv[1] if len(sys.argv) > 1 else "status"
    try:
        if command == "login":
            store.put(asyncio.run(login(settings)))
            print(f"Signed in; the session is saved in {store.where}.")
        elif command == "logout":
            token = store.get()
            if token:
                status = asyncio.run(Maconomy(settings, token).logout())
                print(f"Maconomy answered {status} to the log-out.")
            store.forget()
            print("Session forgotten.")
        elif command == "status":
            token = store.get()
            if not token:
                print(json.dumps({"signed_in": False}))
                return
            renewed = asyncio.run(Maconomy(settings, None).login(f"X-Reconnect {token}"))
            if renewed != token:
                store.put(renewed)
            rotated = renewed != token
            print(json.dumps({"signed_in": True, "rotated": rotated, "where": store.where}))
        else:
            raise SystemExit(f"unknown command {command}; use login, status or logout")
    except MaconomyError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
