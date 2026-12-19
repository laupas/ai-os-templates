# graph: any Microsoft Graph call

A code connector that makes **any** [Microsoft Graph](https://learn.microsoft.com/en-us/graph/api/overview)
call as the signed-in user. The Entra, Outlook and SharePoint connectors each offer a
fixed set of tools; this one offers Graph itself, for everything they do not cover.
No extra license, no container of its own.

Every user signs in with their own work account on the Connectors page, and a turn
hands the server only that user's access token (`AIOS_ACCESS_TOKEN`, and with ai-os
2.35 or later `AIOS_ACCESS_TOKEN_FILE`, read before every call so a long turn
survives a renewal). The connector asks for `https://graph.microsoft.com/.default`, so
the token carries every delegated Graph permission consented for the app
registration; Graph then lets a call through only when that permission is there
**and** the user's own rights allow it. The server stores nothing.

| file | what |
|---|---|
| `connector.yaml` | the manifest: approval for every change, settings |
| `server.py` | the entry point: which tools are offered |
| `container.py` | wires the classes (`dependency-injector`) |
| `graph_path.py` | `GraphPath`: where a call may go; anything else is refused before a call |
| `graph_client.py` | `GraphClient`: the HTTP calls, pages, retries, Graph's refusals |
| `graph_tools.py` | `GraphTools`: the three tools and how their answers are shaped |
| `graph_settings.py`, `graph_response.py`, `graph_error.py`, `token_source.py` | settings, an answer, an error, the token |
| `tests/` | its tests, against a fake Graph |

## Tools

- `whoami`: who is signed in, the tenant, and the permissions (`scp`) the token
  carries. The first thing to look at when Graph answers 403.
- `graph_get(path, version, params, limit, eventual)`: any GET. `path` is a Graph path
  (`/users/{id}/memberOf`), with or without a query, or a full Graph address as
  Graph's own links give it. A collection is followed page after page
  (`@odata.nextLink`) up to `limit` (`max_results`, 25, unless asked for more; at most
  `max_listed`, 1000) and says `complete`. `eventual` sends
  `ConsistencyLevel: eventual` for `$search`, `$count` and advanced filters.
- `graph_request(method, path, body, version, params, eventual)`: POST, PATCH, PUT or
  DELETE with a JSON body, **approved by a human every time**. Gives the status,
  Graph's result and `location` for a background operation. A POST that only reads
  (`/directoryObjects/getByIds`, `/$batch`, `/search/query`) is approved like any
  other; prefer a GET where one exists.

With `read_only` (locked: only an administrator changes it) `graph_request` is not
offered. `allow_beta` (locked, on) decides whether the beta endpoint may be used.

## What is refused before a call

The token goes with every request, so only paths on Graph's own address go out: an
address on another host, `//host`, `.` or `..` segments (also percent-encoded), and
control characters, `\` or `#` are refused, as is a next-page link to another host.
An answer is cut to `max_chars` (40000, locked): a collection loses items from the
end and says so, anything else is cut as text, so one call cannot fill the agent's
context. Binary content (a photo, a file) is described, never returned. A throttled
or briefly unavailable call (429, 503, 504) is tried again when Graph asks to wait
20 seconds or less.

## The connector

```yaml
config:
  code: graph
  oauth:
    authorization_endpoint: https://login.microsoftonline.com/${M365_TENANT_ID}/oauth2/v2.0/authorize
    token_endpoint: https://login.microsoftonline.com/${M365_TENANT_ID}/oauth2/v2.0/token
    client_id: ${M365_CLIENT_ID}
    client_secret: ${M365_CLIENT_SECRET}
    scopes: [https://graph.microsoft.com/.default, offline_access, openid, profile]
sign_in: per_user
```

What it reaches is decided in Entra, by the permissions granted to the app, not here.
One app registration shared with the Entra, Outlook and SharePoint connectors gives
this connector all of their permissions together; give it its own registration for
less.

Run the tests with ai-os's Python, in the ai-os clone:

    uv run pytest <config>/code/graph/tests
