import base64
import json
from pathlib import Path
from typing import Any


class TokenSource:
    """The access token of the turn's sign-in. ai-os rewrites AIOS_ACCESS_TOKEN_FILE with
    every renewal, so it is read before every request and a long turn keeps working; the
    token the turn started with (AIOS_ACCESS_TOKEN) only where there is no file."""

    def __init__(self, token: str | None, token_file: str | None = None) -> None:
        self._started_with = token or None
        self._token_file = token_file or None

    def current(self) -> str | None:
        if self._token_file:
            try:
                return Path(self._token_file).read_text(encoding="utf-8").strip() or None
            except OSError:
                pass
        return self._started_with

    def claims(self) -> dict[str, Any]:
        """The claims of the token, read without checking the signature: only to say who
        is signed in and what the token allows, never to decide anything."""
        try:
            payload = (self.current() or "").split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (IndexError, ValueError):
            return {}
        return claims if isinstance(claims, dict) else {}
