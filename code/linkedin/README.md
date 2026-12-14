# linkedin: posting on LinkedIn as yourself or as a company page

A code connector that posts on the signed-in member's own LinkedIn profile, through
LinkedIn's self-serve
[Share on LinkedIn](https://learn.microsoft.com/en-us/linkedin/consumer/integrations/self-serve/share-on-linkedin)
product. LinkedIn publishes no MCP server of its own; this one calls its API
directly.

Every user signs in with their own LinkedIn account on the Connectors page, and a
turn hands the server only that user's access token (`AIOS_ACCESS_TOKEN`, scopes
`openid profile email w_member_social`). The server stores nothing.

| file | what |
|---|---|
| `connector.yaml` | the manifest: approvals for every post, deletion and comment; default visibility, page, API version |
| `server.py` | the MCP server: 3 tools, 6 as a page |
| `tests/` | its tests, against a fake LinkedIn API |

## Tools

- `whoami`: name, email and person URN of the signed-in member.
- `create_post`: text (at most 3000 characters), optionally a link shared as a card
  (`link_url`, `link_title`, `link_description`) or pictures: `image_url` and, for a
  gallery of up to 20, `more_images`. Each is a JPEG, PNG or GIF up to 8 MB, either a
  public https address (the server loads it) or a picture from the conversation by
  its reference `aios:image/<id>`, which ai-os 2.28.0 and later replace with the file
  (a `data:` URL) before the call reaches the server. `PUBLIC` or `CONNECTIONS`.
  Gives the post's URN and link.
- `delete_post`: one of the member's posts, by URN or link.

Both writing tools are approved by a human every time (`approval.always`): LinkedIn's
API terms do not allow automated posting. An image address must resolve to public
internet addresses only, so a link cannot reach into the installation's own network;
redirects are checked the same way. The token goes only to LinkedIn's own hosts.

## As a company page

With the setting `organization_id` (the page's number, its URN or its link) every
post goes out as that page, through the Community Management API's versioned
`/rest` calls (`LinkedIn-Version` from the setting `api_version`, 202611 by default;
LinkedIn keeps a version about a year). The connector then needs a LinkedIn app with
that product (on an app without other products, as LinkedIn asks) and the scopes
`w_organization_social r_organization_social`; who signs in must be an administrator
or content admin of the page. The Store offers it as the connector **LinkedIn page**.

As a page it also has `list_posts` (the page's posts, newest change first),
`list_comments` (on one post) and `create_comment` (as the page, or as a reply with
`reply_to`), approved like a post. A page posts publicly only. Its text goes out in
LinkedIn's "little text format": reserved characters are escaped, `#word` stays a
hashtag. A link card shows only the title, description and picture given (LinkedIn
does not read the linked page); `image_url` together with `link_url` becomes the
card's picture.

## What LinkedIn does not allow

As a member, self-serve apps write, they do not read: no feed, no list of your own posts, no
messages, no profiles of others, no comments or reactions. Access
tokens last 60 days and come without a refresh token; after that, the agent offers a
sign-in link and the user signs in again. LinkedIn allows 150 calls per member and
day.

## The connector

```yaml
config:
  code: linkedin
  oauth:
    authorization_endpoint: https://www.linkedin.com/oauth/v2/authorization
    token_endpoint: https://www.linkedin.com/oauth/v2/accessToken
    client_id: ${LINKEDIN_CLIENT_ID}
    client_secret: ${LINKEDIN_CLIENT_SECRET}
    auth_method: client_secret_post
    pkce: false          # LinkedIn fails the token step with PKCE
    scopes: [openid, profile, email, w_member_social]
sign_in: per_user
```

The LinkedIn app needs the products *Share on LinkedIn* and *Sign In with LinkedIn
using OpenID Connect*, and ai-os's `/api/oauth/callback` as an authorized redirect
URL.

Needs ai-os 2.22.0 or later (`pkce: false`).
