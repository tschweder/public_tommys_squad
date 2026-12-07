"""agentctl/research/ — the deployment's one egress.

``research`` is the only service TPH can reach that has a route to the
internet. It answers two requests — ``POST /search`` through SearXNG and
``POST /read`` with a page's text — and it holds no database connection and no
model: a page it reads is data, and its own decisions are recorded on the debug
sink under the component ``research`` (``server.COMPONENT``).

- :mod:`agentctl.research.rules` — the rules, as functions taking their inputs
  as arguments: the screen, the URL rule, the address rule, the caps, and the
  one ``GET`` the redirects are checked on;
- :mod:`agentctl.research.server` — the HTTP surface and the session memory of
  what each session's searches found;
- ``python3 -m agentctl.research`` — the service.
"""

