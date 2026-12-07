# Third-party notices

This repository installs no third-party agent harness. A small
number of **ideas** — never source code — were read from other projects and
rewritten here, from scratch, in this repository's own Python. Each is
credited below and named again at the top of the module that carries it.

## DeepSeek Harness

- **Project:** DeepSeek Harness (`@deepseek-ai/dsh`)
- **Licence:** MIT

**What was ported, as ideas, and rewritten here:**

- **Event-sourced sessions.** A session as an ordered, append-only list of
  events, with the state a loop or a UI needs folded from them rather than
  held in a mutable row. Rewritten in `agentctl/tph/sessions.py`.
- **Tool-result pruning.** A long tool result is kept for the model as its
  head and its tail around a marker naming what was left out, while the full
  text still reaches the debug sink. Rewritten in `agentctl/tph/prune.py`,
  under this repository's own cap (8,192 characters; 4,096
  kept at the head, 1,024 at the tail) — a different, smaller cap from the
  Worker loop's own (`agentctl/agent/loop.py`).
- **The question tool's shape.** One tool, `ask_user_question`, that may
  carry several questions in a single call, each with options (the
  recommended one listed first), and no timeout: the turn simply ends and
  waits for the human's answer. Rewritten in `agentctl/tph/tools.py`.
- **Compaction of a long session.** When a conversation approaches its model's
  context window, the oldest span is condensed into one structured summary in
  a single extra request, while the newest span is kept verbatim; the cut never
  splits a tool call from its result, a summary that is not shorter than its
  source is refused, and a request the endpoint refuses for context is
  recovered once. Rewritten in `agentctl/tph/compact.py`, with
  this repository's own numbers (a threshold at the smaller of 80% of the
  window and the window less the reserved output and an 8,192-token headroom; a
  16% retained tail) — DeepSeek Harness's defaults differ.

None of DeepSeek Harness's own code is copied, installed, pinned or embedded
anywhere in this repository; only the four ideas above were read and
rewritten from scratch, and each is tested here (`tests/test_planner_sessions.py`,
`tests/test_tph_loop.py`, `tests/test_tph_compaction.py`).

## graphify

- **Project:** graphify (`Graphify-Labs/graphify`, published as `graphifyy`),
  read at commit `06aa51b` on 2026-11-11
- **Licence:** Apache-2.0
- **Why it is not a dependency:** the library was read and measured before
  the decision. Carrying it would have added 31 Python wheels (164 MB
  unpacked), so the idea was ported instead

**What was ported, as ideas, and rewritten here:**

- **A code graph extracted from the syntax tree alone.** A project's source
  read into elements and `imports` and `calls` relationships with no model and
  no network, each relationship carrying the file and line that states it and
  a confidence label that says whether the line states it (`EXTRACTED`) or a
  binding resolves it (`INFERRED`). Rewritten in `agentctl/codegraph.py`
  with the standard library only — Python by `ast`, the other languages
  by this repository's own line patterns — where graphify reads 30+ languages
  with tree-sitter grammars, none of which is installed here.
- **The dependents walk.** Following those relationships backwards from a file
  to say what depends on it, and at which line. Rewritten in
  `agentctl/codegraph.py` as a one-hop walk keyed on paths, never
  on node ids — graphify's own traversal keys on ids and
  walks further.
- **The graph as one stored document.** The extraction's result kept as a
  single JSON document per commit. Rewritten in `agentctl/codegraph_store.py`
  as one insert-only row per claim in the Queue, in this
  repository's own shape, rather than a file in the project's tree.

None of graphify's own code is copied, installed, pinned or embedded anywhere
in this repository — not the library, its grammars, its MCP server, its skill
directory, its always-on instruction block or its git hook; only the three
ideas above were read and rewritten from scratch, and each is tested here
(`tests/test_codegraph_extract.py`, `tests/test_codegraph_prescreen.py`,
`tests/test_codegraph_snapshot.py`). `tests/test_codegraph_deploy.py` is what
fails when a part of the refused tool appears.
