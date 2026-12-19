import re
from typing import Any, Literal
from urllib.parse import parse_qsl, unquote, urlsplit

from graph_error import GraphError
from pydantic import BaseModel

VERSIONED = re.compile(r"^/(v1\.0|beta)(/.*)?$", re.IGNORECASE)
CONTROL = re.compile(r"[\x00-\x1f\x7f\\#]")


class GraphPath(BaseModel):
    """Where a Graph call goes: the API version, the resource path below it and the query.
    Built only by `parse`, which refuses anything that is not a path on Graph, since the
    user's token goes with the request."""

    version: Literal["v1.0", "beta"]
    path: str
    query: dict[str, str]

    @property
    def address(self) -> str:
        """The path below Graph's root, version included: `/v1.0/me`."""
        return f"/{self.version}{self.path}"

    @classmethod
    def parse(
        cls, path: str, version: str, params: dict[str, Any] | None, root: str
    ) -> "GraphPath":
        """A path such as `/users/{id}/memberOf?$select=displayName`, or a full Graph
        address (`https://graph.microsoft.com/beta/me`, as Graph's own links give it).
        A version in the path wins over `version`; `params` win over the path's query."""
        text = path.strip()
        if CONTROL.search(text):
            raise GraphError("the path has a character Graph paths do not have (control, \\ or #)")
        if text.lower().startswith(root.lower() + "/"):
            text = text[len(root) :]
        elif "://" in text or text.startswith("//"):
            raise GraphError(
                "only Microsoft Graph: give a path such as /me or /users/{id}, "
                "or an address on " + root
            )
        if not text.startswith("/"):
            text = "/" + text
        parts = urlsplit(text)
        resource = parts.path
        found = VERSIONED.match(resource)
        if found:
            version = found.group(1).lower()
            resource = found.group(2) or ""
        if version not in ("v1.0", "beta"):
            raise GraphError("the version is v1.0 or beta")
        if any(segment in (".", "..") for segment in unquote(resource).split("/")):
            raise GraphError("the path may not contain . or .. segments")
        if resource.strip("/") == "":
            raise GraphError("say which resource, e.g. /me, /users or /groups/{id}/members")
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        query.update({str(k): str(v) for k, v in (params or {}).items()})
        return cls(version=version, path=resource, query=query)  # type: ignore[arg-type]
