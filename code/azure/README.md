# azure: Microsoft Azure through Azure Resource Manager

A code connector for the subscriptions, resource groups and resources of Microsoft
Azure, their costs, activity log, metrics, role assignments and Advisor
recommendations. It calls
[Azure Resource Manager](https://learn.microsoft.com/en-us/rest/api/azure/) directly:
no Azure CLI, no extra license, no container of its own.

Every user signs in with their own work account on the Connectors page, and a turn
hands the server only that user's access token (`AIOS_ACCESS_TOKEN`, for
`https://management.azure.com/user_impersonation`). Azure lets a call through only
when the user's own role assignments allow it: a Reader reads, a Virtual Machine
Contributor starts and stops machines, and nobody gets more than in the Azure portal.
The server stores nothing.

Microsoft's own [Azure MCP Server](https://github.com/microsoft/mcp) covers more
services, but over stdio it signs in as one identity (a service principal or the Azure
CLI) for everybody; signing in per user needs it hosted as a remote server with
on-behalf-of. This connector is the per-user way, with fewer, broader tools.

| file | what |
|---|---|
| `connector.yaml` | the manifest: approvals for every change, settings (`read_only`, limits) |
| `server.py` | the MCP server: 11 tools that read, 2 that change |
| `tests/` | its tests, against a fake Resource Manager |

## Tools

Reading: `whoami` (account, tenant, subscriptions), `list_subscriptions`,
`list_resource_groups`, `list_resources` (by resource group, type or part of the
name), `get_resource` (everything about one resource; the API version is looked up in
its provider), `query_resources` (Azure Resource Graph, KQL, across subscriptions),
`costs` (actual costs by resource group, service, resource, location or meter, or per
day; Cost Management), `activity_log` (who did what, up to 90 days, `failed_only`),
`metrics` (Azure Monitor; without names it lists what a resource has),
`role_assignments` (at a scope and inherited, `include_below`), and
`advisor_recommendations` (with savings for cost).

Changing, each approved by a human first: `set_power_state` (start, stop, deallocate,
restart a virtual machine; start, stop, restart a web app or Function app) and
`set_tags` (merge, remove or replace tags on a resource, resource group or
subscription). With the setting `read_only` (locked: only an administrator changes it)
neither is offered. Deleting and creating resources and assigning roles are left out on
purpose: they belong in the portal, in infrastructure as code, or in PIM.

Subscriptions are given by id or name, and may be left out when the user sees only
one. Resources are given by their full id (`/subscriptions/…`); anything else, a query
or `..` is refused before a call, since the token goes with it. Every listing follows
Azure's pages (`nextLink`, only to the Resource Manager address) up to `max_listed`
(1000, locked) and answers `complete`; queries, the activity log and cost breakdowns
give `max_results` (25, locked) unless the agent asks for more. A throttled call (429)
is tried again when Azure asks to wait 20 seconds or less; Cost Management throttles
often.

## The connector

```yaml
config:
  code: azure
  oauth:
    authorization_endpoint: https://login.microsoftonline.com/${M365_TENANT_ID}/oauth2/v2.0/authorize
    token_endpoint: https://login.microsoftonline.com/${M365_TENANT_ID}/oauth2/v2.0/token
    client_id: ${M365_CLIENT_ID}
    client_secret: ${M365_CLIENT_SECRET}
    scopes: [https://management.azure.com/user_impersonation, offline_access]
sign_in: per_user
```

`user_impersonation` on Azure Service Management needs no admin consent, but a tenant
may require it. What a user reaches is decided by their Azure role assignments, not by
the app.

Needs ai-os with sign-in for code connectors (`AIOS_ACCESS_TOKEN`). With ai-os
2.35.0 or later it reads the token again before every call
(`AIOS_ACCESS_TOKEN_FILE`), so a turn that runs longer than the token (a long
workflow, an approval that waits) keeps working; with an older ai-os such a turn
fails with "sign in again".
