# entra: Microsoft Entra ID through Microsoft Graph

A code connector for the users, groups, roles, sign-ins, authentication methods, app
registrations and audit log of a Microsoft Entra tenant. It calls
[Microsoft Graph](https://learn.microsoft.com/en-us/graph/api/resources/azure-ad-overview)
directly: no extra license, no container of its own.

Every user signs in with their own work account on the Connectors page, and a turn
hands the server only that user's access token (`AIOS_ACCESS_TOKEN`). The
permissions are delegated, so Graph lets a call through only when the user's own
Entra role allows it: a member without an admin role looks people and groups up, a
User or Groups Administrator changes them. The server stores nothing.

| file | what |
|---|---|
| `connector.yaml` | the manifest: approvals for every change, settings (`read_only`, limits) |
| `server.py` | the MCP server: 15 tools that read, 12 that change |
| `tests/` | its tests, against a fake Graph |

## Tools

Reading: `whoami` (the user's own active roles), `find_users`, `list_users` (all
users, or by department, job title, enabled, guests), `get_user` (profile,
state, manager), `user_memberships` (groups and roles, `indirect` for nested),
`user_sign_ins` (last 1 to 30 days; needs Entra ID P1), `user_auth_methods` (which
methods, never secrets), `find_groups`, `list_groups` (all groups, or by kind and
dynamic membership), `get_group` (owners, member count),
`group_members`, `list_role_holders`, `find_apps` (secrets and certificates with the
days left), `audit_log` (directory changes, optionally by one user),
`list_deleted_users` (deleted in the last 30 days, with the days left).

Changing, each approved by a human first: `create_user` (cloud user with a random
temporary password), `delete_user` (restorable for 30 days), `restore_user`,
`reset_password` (a random temporary password, to change at the next sign-in),
`update_user` (profile fields and
`account_enabled`), `set_manager`, `revoke_sessions`, `create_group` (security or
Microsoft 365, assigned membership), `update_group`, `delete_group`,
`add_group_member` and `remove_group_member` (`as_owner` for owners). With the
setting `read_only` (locked: only an administrator changes it) none of these is
offered. Role assignments are left out on purpose: they belong in the Entra admin
center, where PIM and its approvals apply.

Temporary passwords come from Python's `secrets` (16 characters, every kind, no
look-alikes) and are made by the server, never by the agent; the agent only sees one
in the tool's answer, once, so it lands in the conversation and its transcript.
Nobody deletes themselves or resets their own password here, and users synced from
on-premises are left to Active Directory. Password resets need no extra permission:
`User.ReadWrite.All` covers `passwordProfile`, and Graph lets it through for a User
Administrator (or Helpdesk Administrator, for non-admins).

Users are given by id, user principal name or mail address; groups by id or exact
name. Every listing, search and log follows Graph's pages (`@odata.nextLink`, only
to the Graph address: the token goes nowhere else) up to `max_listed` items (1000,
locked) and answers `complete`, and `total` when Graph counts. Searches, sign-ins
and the audit log give `max_results` (25, locked) unless the agent asks for more;
listings give up to `max_listed`. Role holders are read role by role, not through
`$expand`, which stops at 20.

## The connector

```yaml
config:
  code: entra
  oauth:
    authorization_endpoint: https://login.microsoftonline.com/${M365_TENANT_ID}/oauth2/v2.0/authorize
    token_endpoint: https://login.microsoftonline.com/${M365_TENANT_ID}/oauth2/v2.0/token
    client_id: ${M365_CLIENT_ID}
    client_secret: ${M365_CLIENT_SECRET}
    scopes: [User.Read, User.ReadWrite.All, Group.ReadWrite.All, Directory.Read.All,
             RoleManagement.Read.Directory, AuditLog.Read.All,
             UserAuthenticationMethod.Read.All, Application.Read.All, offline_access]
sign_in: per_user
```

Most of these need admin consent once. For read only, `User.Read.All` and
`Group.Read.All` replace the two `ReadWrite` permissions. Delegated `.All` means
everything *the user's role* reaches, not the whole tenant for everybody.

Needs ai-os with sign-in for code connectors (`AIOS_ACCESS_TOKEN`). With ai-os
2.35.0 or later it reads the token again before every call
(`AIOS_ACCESS_TOKEN_FILE`), so a turn that runs longer than the token (a long
workflow, an approval that waits) keeps working; with an older ai-os such a turn
fails with "sign in again".
