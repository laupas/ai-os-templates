import json
from datetime import UTC, datetime
from typing import Any, Literal

from graph_client import GraphClient
from graph_error import GraphError
from graph_path import GraphPath
from graph_response import GraphResponse
from graph_settings import GraphSettings
from token_source import TokenSource

ME_FIELDS = "id,displayName,userPrincipalName,mail,jobTitle,department"


class GraphTools:
    """The connector's tools: any Microsoft Graph call, as the signed-in user. Graph
    itself decides what goes through: the user's own rights, within the delegated
    permissions consented for the app."""

    def __init__(self, client: GraphClient, tokens: TokenSource, settings: GraphSettings) -> None:
        self._client = client
        self._tokens = tokens
        self._settings = settings

    async def whoami(self) -> str:
        """Who is signed in, in which tenant, and which Graph permissions the token
        carries (`scopes`). Use it to explain a 403: a path needs a permission that is
        not in the list, or a role the user does not hold."""
        me = await self._client.send("GET", self._where("/me", "v1.0", {"$select": ME_FIELDS}))
        claims = self._tokens.claims()
        expires = claims.get("exp")
        answer: dict[str, Any] = {
            "user": _plain(me.data),
            "tenant_id": claims.get("tid"),
            "scopes": sorted(str(claims.get("scp") or "").split()),
        }
        if isinstance(expires, int | float):
            answer["token_expires"] = datetime.fromtimestamp(expires, UTC).isoformat()
        return self._fit(answer)

    async def graph_get(
        self,
        path: str,
        version: Literal["v1.0", "beta"] = "v1.0",
        params: dict[str, str] | None = None,
        limit: int | None = None,
        eventual: bool = False,
    ) -> str:
        """Read anything from Microsoft Graph with a GET, e.g. `/me`, `/users`,
        `/users/{id}/memberOf`, `/groups/{id}/members`, `/applications`,
        `/servicePrincipals`, `/directoryRoles`, `/auditLogs/signIns`,
        `/sites/{host}:/sites/{name}`, `/me/drive/root/children`, `/subscribedSkus`,
        `/security/alerts_v2`, `/deviceManagement/managedDevices`.

        - `path` may carry a query (`/users?$filter=department eq 'IT'`) or be a full
          Graph address as Graph's own links give it; `params` adds OData options
          (`$select`, `$filter`, `$expand`, `$top`, `$orderby`, `$search`, `$count`).
          Always `$select` only the fields you need: answers are cut to a size limit.
        - `version` is `v1.0`, or `beta` for what only exists there.
        - A collection (`value`) is read page after page up to `limit` items (a
          default applies) and says `complete`; when false, ask again with a higher
          `limit` or narrow it down, never present it as all.
        - `eventual: true` sends `ConsistencyLevel: eventual`, which Graph wants for
          `$search`, `$count` and some `$filter`s on users, groups and directory
          objects.
        An object id (e.g. a principal of an Azure role assignment) is named by
        `/directoryObjects/{id}`; up to 15 at once with
        `/users?$filter=id in ('…','…')`, the same for `/groups` and
        `/servicePrincipals`."""
        where = self._where(path, version, params)
        response = await self._client.send("GET", where, eventual=eventual)
        data = response.data
        if isinstance(data, dict) and isinstance(data.get("value"), list):
            return await self._collection(data, limit, eventual)
        return self._fit(self._body(response))

    async def graph_request(
        self,
        method: Literal["POST", "PATCH", "PUT", "DELETE"],
        path: str,
        body: dict[str, Any] | list[Any] | None = None,
        version: Literal["v1.0", "beta"] = "v1.0",
        params: dict[str, str] | None = None,
        eventual: bool = False,
    ) -> str:
        """Change something in Microsoft Graph, or call an action that Graph only offers
        as a POST: create (POST), update (PATCH), replace (PUT) or delete (DELETE).
        A human approves every call before it is made. Examples: PATCH `/users/{id}`
        with `{"jobTitle": "…"}`; POST `/groups/{id}/members/$ref` with
        `{"@odata.id": "https://graph.microsoft.com/v1.0/directoryObjects/{id}"}`;
        DELETE `/groups/{id}/members/{member id}/$ref`; POST
        `/directoryObjects/getByIds` with `{"ids": [...]}` to name several objects;
        POST `/$batch` for up to 20 requests in one.

        `body` is JSON (binary uploads are not possible here). The answer gives the
        status, Graph's result when it sent one, and `location` for an operation Graph
        runs in the background (202)."""
        where = self._where(path, version, params)
        response = await self._client.send(method, where, body, eventual)
        answer: dict[str, Any] = {"status": response.status}
        if response.location:
            answer["location"] = response.location
        if response.size:
            answer["result"] = self._body(response)
        return self._fit(answer)

    def _where(self, path: str, version: str, params: dict[str, Any] | None) -> GraphPath:
        where = GraphPath.parse(path, version, params, self._client.root)
        if where.version == "beta" and not self._settings.allow_beta:
            raise GraphError("the beta version is switched off for this connector: use v1.0")
        return where

    async def _collection(self, first: dict[str, Any], limit: int | None, eventual: bool) -> str:
        most = self._settings.wanted(limit)
        rows, more = await self._client.collect(first, most, eventual)
        answer: dict[str, Any] = {"value": rows, "complete": not more}
        total = first.get("@odata.count")
        if isinstance(total, int):
            answer["count"] = total
        if first.get("@odata.deltaLink"):
            answer["delta_link"] = first["@odata.deltaLink"]
        if more:
            answer["note"] = self._more(len(rows), total)
        return self._fit(answer)

    def _more(self, shown: int, total: int | None) -> str:
        most = self._settings.max_listed
        of = f" of {total}" if total is not None else ""
        if shown < most:
            hint = f"ask again with a higher limit (at most {most}) or narrow it down"
        else:
            hint = f"that is the most one call gives ({most}): narrow it down"
        return f"only the first {shown}{of}: there are more; {hint}"

    @staticmethod
    def _body(response: GraphResponse) -> Any:
        if response.data is not None:
            return _plain(response.data)
        if response.text is not None:
            return {"content_type": response.content_type, "text": response.text}
        if response.size:
            return {
                "content_type": response.content_type,
                "bytes": response.size,
                "note": "binary content is not returned",
            }
        return {}

    def _fit(self, answer: Any) -> str:
        """The answer as JSON, within `max_chars`: a collection loses rows from the end
        and says so, anything else is cut as text."""
        most = self._settings.max_chars
        text = _json(answer)
        if len(text) <= most:
            return text
        rows = answer.get("value") if isinstance(answer, dict) else None
        if isinstance(rows, list):
            keep = rows
            while keep and len(text) > most:
                keep = keep[: min(len(keep) - 1, len(keep) * most // len(text))]
                text = _json(
                    {
                        **answer,
                        "value": keep,
                        "complete": False,
                        "note": (
                            f"cut to {len(keep)} of {len(rows)} items read, to stay within "
                            f"{most} characters: $select fewer fields or ask for fewer"
                        ),
                    }
                )
            return text
        return _json(
            {
                "truncated": True,
                "note": f"cut to {most} characters: $select fewer fields or $expand less",
                "text": text[:most],
            }
        )


def _plain(data: Any) -> Any:
    """Graph's answer without its `@odata.context`, which only names the schema."""
    if isinstance(data, dict):
        return {k: v for k, v in data.items() if k != "@odata.context"}
    return data


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
