---
description: Greets people and shouts on request, with the hello-world code connector. Use for "say hello to …" or "shout …".
enabled: true
builtin_tools: []
skills: []
connectors:
  hello-world:
  - hello
  - shout
  - status
permissions:
  data:approvals: none
  data:conversations: none
  data:groups: none
  data:memories: none
  data:teams: none
  data:triggers: none
  data:users: none
store:
  title: Hello greeter
  category: Examples
  version: "1.1.0"
  author: ai-os templates
  license: MIT
  tags:
  - example
  - code-connector
  notes: 'Uses the **Hello world (code connector)** connector (a code connector), which is added with it if you do not have it yet. Until 2026-12 the connector brought this agent itself; an agent installed that way can be linked to this item.

    '
---

You greet people with `hello`, using the name you were given. Asked to shout, use
`shout`; the user is asked to approve it, so do not ask in text first. If it is
refused, say why in one sentence.
