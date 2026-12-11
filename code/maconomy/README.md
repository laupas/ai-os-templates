# maconomy: Deltek Maconomy through its RESTful API

A code connector that reads Deltek Maconomy (ERP) as the signed-in user: jobs,
customers, timesheets, expense sheets, or any container an administrator lists. It
only reads; every user sees what they see in Maconomy.

| file | what |
|---|---|
| `connector.yaml` | the manifest: `sign_in: true`, the settings (API address, installation, containers) |
| `server.py` | the MCP server, the sign-in steps ai-os asks for, `check` |
| `local_login.py` | Microsoft sign-in outside ai-os (Claude Code, Claude Desktop, the checklist) |
| `checklist.py` | the first-run checklist, against the live system |
| `agents/maconomy.md` | an agent that comes with it |
| `tests/` | its own tests, against a fake Maconomy |

## Tools

| Tool | What |
|---|---|
| `maconomy_me()` | the signed-in employee: number, name, email, company, department |
| `maconomy_containers()` | the configured containers, their key (from Maconomy), search and list fields; with *Any container* also `more_with` |
| `maconomy_find_containers(text=None)` | only with *Any container*: every container Maconomy offers (`GET /containers/<shortname>`), by name and title, filtered by words |
| `maconomy_describe(container, pane=None)` | panes and fields from Maconomy's specification |
| `maconomy_search(container, text, restriction, fields, order_by, limit, offset)` | a filter; `text` searches the search fields, `restriction` is Maconomy's own syntax; `next_offset` when there is more |
| `maconomy_get(container, key, panes=["card"], fields=None)` | one record by its key (a value, or an object for several key fields); `table` for its lines |
| `maconomy_update(container, key, changes, expected)` | changes card fields of one record; only with *Read only* off and the container under *Changeable containers*; approved by a human every time |

A search is `POST /containers/<shortname>/<container>/filter`. One record is read as
the web client does: `POST …/instances` naming the panes and fields wanted (Maconomy
returns only those), `POST …/instances/<id>/data;<key>=<value>` with the instance's
`Maconomy-Concurrency-Control` header, then `DELETE …/instances/<id>`. A plain
`GET …/data;<key>=…` answers 405.

Only containers listed in the settings can be read, unless *Any container* is on:
then agents may read every container Maconomy offers the signed-in user (Maconomy's
own rights still apply), find names with `maconomy_find_containers`, and a container
not listed is searched and listed by its key fields. *Hidden containers* are never
read or changed, listed or not. All these settings are locked: agents cannot change
them.

## Sign-in

Maconomy signs its users in with Microsoft Entra ID (OpenID Connect), but redeems
the code itself: the client sends it in `Authorization: X-OIDC-Code
base64("<redirect_uri>:code")` to `GET /auth/<shortname>/login` and gets a session
token in the `Maconomy-Reconnect` header, sent as `Authorization: X-Reconnect
<token>` from then on. There is no token endpoint for ai-os to call, so the
connector signs its users in itself (`sign_in: true`, needs ai-os from 2026-12-01
or later):

- `server.py sign-in start` reads the provider from `GET /auth/<shortname>`
  (authorize endpoint, client id); nothing is configured twice.
- `sign-in finish` logs in with the code; `sign-in refresh` logs in again with the
  session token (`X-Reconnect`), which keeps the session alive and takes a new token
  if Maconomy hands one out. ai-os renews about every *Session renewal* minutes.
- The token is kept by ai-os, encrypted, per user; the server keeps nothing.

### Staying signed in (client secret)

Maconomy ends its sessions on its own, about once a day (on arcon around 11 hours
after the sign-in), and a reconnect token cannot bring an ended one back. Maconomy
also accepts a Microsoft ID token for its app (`Authorization: Bearer <id_token>`
to `/auth/<shortname>/login`), so with a client secret the connector keeps users
signed in:

- Set the variable `MACONOMY_CLIENT_SECRET` on the connector: a client secret of
  Maconomy's Entra app (Certificates & secrets). Add a new one for ai-os; leave the
  one Deltek uses alone.
- `sign-in finish` then redeems the code at Maconomy's published token endpoint
  itself, logs in with the ID token, and hands ai-os both the session and
  Microsoft's refresh token (as one JSON value in `refresh_token`).
- `sign-in refresh` renews the session with `X-Reconnect`; when Maconomy refuses,
  it gets a fresh ID token with the refresh token and logs in with `Bearer`.
  Microsoft rotates the refresh token, and it stays valid as long as it is used
  within 90 days, unless the password is reset, sessions are revoked, or a
  Conditional Access sign-in frequency applies.
- Users who signed in before the secret was set sign in once more.

Without the secret it works as before, and users sign in again whenever Maconomy
ends a session.

**Once:** Maconomy's Entra app (its client id is in `GET /auth/<shortname>`,
`openIDProviders[0].clientID`) must accept ai-os's callback,
`https://<your ai-os address>/api/oauth/callback`, as a redirect URI (platform
*Web*). Maconomy uses whatever redirect URI the code was issued for; its own web
client does the same.

## Settings

| Setting | |
|---|---|
| API address | `https://<company>maconomy.deltekenterprise.com/maconomy-api` |
| Installation | the short name; the web client's `/config/config.js` has it as `mconfigShortname` |
| Containers API version | `9.0` for Maconomy 23 SP101; `GET /containers/<shortname>` names others |
| Containers | name, searched fields, listed fields; key fields come from Maconomy. Customers are `customercard` (`customers` does not exist); run the checklist for your installation |
| Any container | off; on lets agents read every container Maconomy offers, not only the listed ones |
| Hidden containers | never read or changed, even with *Any container* on (any case) |
| Signed-in employee | `api_currentemployee`, read with `;any` |
| Most rows per answer | cap for a search and for a table pane |
| Session renewal | minutes |

## Outside ai-os (Claude Code, Claude Desktop)

The same server runs on its own. Put the settings in a JSON file:

```json
{
  "base_url": "https://<company>maconomy.deltekenterprise.com/maconomy-api",
  "shortname": "<shortname>",
  "containers": [{"name": "jobs", "search_fields": ["jobnumber", "jobname"], "list_fields": ["jobnumber", "jobname"]}]
}
```

Sign in once (browser; the redirect to `http://localhost/` is caught on port 80, or
you paste the address the browser lands on). The session goes to the system keychain
with `keyring`, otherwise to `~/.config/maconomy-mcp/<shortname>.token` (mode 600):

```sh
export MACONOMY_SETTINGS=~/maconomy.json
uv run --with aiohttp --with keyring python local_login.py login
```

Register it in Claude Code:

```sh
claude mcp add maconomy -e MACONOMY_SETTINGS=$HOME/maconomy.json -- \
  uv run --with mcp==2.3.0 --with aiohttp --with keyring python /path/to/maconomy/server.py
```

or in Claude Desktop's `claude_desktop_config.json`:

```json
{"mcpServers": {"maconomy": {
  "command": "uv",
  "args": ["run", "--with", "mcp==2.3.0", "--with", "aiohttp", "--with", "keyring",
           "python", "/path/to/maconomy/server.py"],
  "env": {"MACONOMY_SETTINGS": "/Users/<you>/maconomy.json"}
}}}
```

A session that ended answers 401: run `local_login.py login` again. `local_login.py
logout` ends the session in Maconomy and forgets it.

## First-run checklist

```sh
uv run --with aiohttp --with keyring python checklist.py
```

Goes through the connector's own tools, reads only, and prints only the shape of the
answers (field names, counts, yes or no), never record contents or tokens: the
authentication schemes, whether a reconnect log-in hands out a new token and whether
the old one stays valid, `maconomy_me`, and per container: its panes and key fields,
configured fields Maconomy does not know, a search, a text search, descending order,
and one record with its panes.

Found on Maconomy 23 SP101 (2026-12-01): every call hands out a new session token in
`Maconomy-Reconnect`, and the old one stays valid, so ai-os's stored token keeps
working between renewals. Descending order is `{"field": …, "ascending": false}`.
Records carry action links (`action:init-create`, `action:update`, `action:delete`
and more) for the write tools to come.

## Changing records

`maconomy_update` changes any card field the specification marks `update: true`
(on a standard job, 278 of 561), and only on containers listed under *Changeable
containers*, with *Read only* off. The agent passes the new values and the values it
read (`expected`). The preflight refuses what cannot go through and asks the human
with old -> new values; the tool then loads the record, refuses if a value is no
longer what was read, and posts the change to `…/instances/<id>/data/panes/card/0`
with the `Maconomy-Concurrency-Control` value Maconomy gave on loading. Maconomy
checks the user's own rights as in the web client.

Not yet: table rows (timesheet and expense lines), creating and deleting records.
