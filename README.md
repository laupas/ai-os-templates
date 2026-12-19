# ai-os templates

Agents, connectors, triggers and a code connector for
[ai-os](https://github.com/laupas/ai-os), to add one at a time from the console's
**Store** page. ai-os lists this repository as a store source by default.

| Kind | Items |
|---|---|
| Connectors | Google Calendar, Gmail, Google Drive, Google Contacts (Google's own MCP servers), Outlook mail and calendar, SharePoint and OneDrive, Microsoft Entra ID (code connectors, Microsoft Graph), Microsoft Graph itself, any call (code connector), Microsoft Azure (code connector, Azure Resource Manager), SharePoint pages with embeds (code connector, SharePoint REST), Microsoft 365 (Work IQ, needs Work IQ billing), Deltek Maconomy (code connector, read only), LinkedIn posting as yourself or as a company page (code connector, per user), Azure DevOps, monday.com, Playwright browser, GitHub (read-only), Homey, Hello world (code connector) |
| Agents | azure, linkedin, calendar, contacts, inbox-triage, drive, browser, github, homey, weather, second-brain, maconomy-projects, general (questions and web research), log-checker (ai-os's own errors and warnings) |
| Skills | sharepoint-report (everything an agent needs to deliver an HTML report in SharePoint; for any agent whose outcome is a report), message-style (writing a message or mail in the user's voice) |
| Triggers | Morning brief, Weekly inbox summary |

Adding an agent also adds the connectors and skills it uses from here, if you do not
have them yet; the Store page asks for the values they need (an OAuth client, a
token) on the way. What you already have is never overwritten unless you choose to
replace it. Once added, an item is yours: change it in the console like anything
else.

## Using another source

A store source is any git repository laid out like this one. Add it on the Store
page (its https URL, and a branch if not the default), or in `aios.yaml`:

```yaml
store:
  sources:
    - url: https://github.com/laupas/ai-os-templates
    - url: https://github.com/<you>/<your-templates>
      branch: main
```

Only add sources you trust: an agent's prompt decides what it does with the tools it
is granted, and a code connector runs its code inside your installation.

## Layout

The same files as an ai-os configuration repository:

| Path | What |
|---|---|
| `store.yaml` | `name` and `description` of the source |
| `agents/<id>.md` | an agent: YAML front matter (`description`, `model`, `enabled`, `builtin_tools`, `skills`, `connectors`, `permissions`), then the prompt. `connectors` maps a connector id to the tools granted on it, or `null` for all. `permissions` sets what the agent may do with ai-os's stored data, one `data:<collection>` each (see below) |
| `skills/<id>/SKILL.md` | a skill: `name`, `description`, then the instructions |
| `connectors/<id>.yaml` | an MCP server: `description`, `config` (one server in Claude Code's `.mcp.json` shape), `enabled`, `sign_in` (`shared` or `per_user`), `shared_fallback` |
| `code/<name>/` | a code connector (`connector.yaml`, `server.py`), offered through a connector whose config is `{code: <name>}`. It brings no agents: an agent for it is an item of its own under `agents/` |
| `triggers/<id>.yaml` | a trigger: `name`, `prompt`, `cron` or `once_at`, `timezone`, `agent`, `enabled`, `max_lateness_minutes`. No user: it runs for whoever adds it |

### Permissions of an agent

Every agent has ai-os's data tools (`data_query`, `data_put`, …); do not grant them
under `connectors`. What they reach is the agent's `permissions`, over the
installation's own (Settings → Permissions):

```yaml
permissions:
  data:approvals: none
  data:conversations: none
  data:groups: none
  data:memories: read      # reads the user's preferences
  data:teams: none
  data:triggers: none
  data:users: none
```

A template only narrows: `none` and `read` are taken over, `ask` and `write` (and a
tool's `allow`) are the installation's to give and are dropped when the agent is
added. Name every collection the agent does not need as `none`; one left out
follows the installation's setting. An agent that writes a collection (the inbox
triage writes memories) leaves it out. On an update ai-os keeps the permissions
the installation set. A template without `permissions` is read the way it was
before (2026-12): granted data tools for read or write, none without them.

### The `store:` block

Every item may carry a `store:` block (in the front matter of a `.md` file) that
ai-os uses on the Store page and drops when it adds the item:

```yaml
store:
  title: Google Calendar          # the name shown; default: the id
  category: Google                # grouping on the Store page
  version: "1.0.0"                # semantic versioning, quoted
  author: ai-os templates
  license: MIT
  homepage: https://developers.google.com/workspace/calendar/api/guides/configure-mcp-server
  tags: [google, calendar, oauth] # short, lower-case
  notes: |                        # Markdown shown before adding: setup steps
    Create an OAuth client ...
  variables:                      # asked for when adding, saved as Variables
    - variable: GOOGLE_AIOS_CLIENT_ID
      label: Google OAuth client id
      hint: Where to find it
      secret: false               # true (the default): stored encrypted, never shown
      required: true
  requires: [connectors/google-calendar]   # more items to add with it
```

Requirements an item implies need no listing: an agent needs its connectors and
skills, a trigger its agent.

`homepage` links to the upstream server or service; leave it out where there is
none. ai-os offers an update when an item's `version` in a source is higher than
the version installed, so **bump `version` on every change to an item**: a fix
raises the last number, a new ability the middle one, a change that needs the
installation to do something (a new variable, a renamed tool) the first.

## Contributing

- One item per file, named by its id (lower-case letters, digits and dashes).
- Every item has `version`, `author`, `license` and `tags` in its `store:` block;
  raise `version` with each change.
- No secrets and no personal data: every key, token or per-installation value is a
  `${VARIABLE}` with an entry under `store.variables`.
- Give a connector's write tools some thought: ai-os asks for approval according to
  the installation's rules, but a narrow grant on the agent is the first guard.
- Prompts in English, short, and explicit about what the agent must never do.

## License

MIT
