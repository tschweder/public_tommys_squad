# Modules and routes — the index

What each module under `agentctl/` and `planner_panel/` is for, and which routes the panel's
router serves. It is written once by hand from the tree and reviewed; `scripts/check_module_index.py`
proves it still matches, in both directions, and never rewrites it.

**Modules.** Every `.py` file under the two packages has one row: the dotted module name, the file,
and its purpose, taken from the module's own docstring (or its first header comment) and shortened.
It says nothing the module does not. A package's `__init__.py` is aggregated into its package:
`planner_panel/__init__.py` is the module `planner_panel`, and an `__init__.py` gets no row of its
own. `__pycache__` is not a module.

**Routes.** Every `(method, path)` `planner_panel.routes.register_all` registers has one row, with
the module that registers it. The set is read from the router's own registry — the objects
`Router.add` appended, `Router._routes` — never from a list written here or anywhere else. The
panel's static shell and the login, logout and whoami routes are mounted by `planner_panel/server.py`
and `planner_panel/auth.py`, which `register_all` does not call, so they are outside this table.

## Modules

| Module | File | Purpose |
|---|---|---|
| `agentctl` | `agentctl/__init__.py` | the Scheduler: the package that holds the builder, the queue, the Sandbox, the gates and the command line |
| `agentctl.__main__` | `agentctl/__main__.py` | the CLI's entry point, which dispatches to `agentctl.cli` |
| `agentctl.agent` | `agentctl/agent/__init__.py` | the agent loop that runs in the builder |
| `agentctl.agent.anthropic_native` | `agentctl/agent/anthropic_native.py` | Anthropic's Messages API for a provider that speaks it: the conversation translated, the cache breakpoints, effort, and the reply read back |
| `agentctl.agent.history` | `agentctl/agent/history.py` | the provider-neutral conversation |
| `agentctl.agent.loop` | `agentctl/agent/loop.py` | run_worker, the loop that drives a Worker |
| `agentctl.agent.model` | `agentctl/agent/model.py` | the model client |
| `agentctl.agent.tools` | `agentctl/agent/tools.py` | the five Worker tools |
| `agentctl.agent_messages` | `agentctl/agent_messages.py` | a Task's traffic as typed records: append deduped on its source, read forward |
| `agentctl.architecture` | `agentctl/architecture.py` | the Architecture Model's client, pre-screen and graph, and the comparison of two models the Model Worker's gate reads, and planned against built |
| `agentctl.attempt` | `agentctl/attempt.py` | the one Attempt seam |
| `agentctl.board_http` | `agentctl/board_http.py` | the board server over HTTP |
| `agentctl.board_mcp` | `agentctl/board_mcp.py` | the board MCP server: one door over the tool functions |
| `agentctl.board_messages` | `agentctl/board_messages.py` | the exchange with an external client |
| `agentctl.bootstrap` | `agentctl/bootstrap.py` | one-shot bring-up of a fresh device |
| `agentctl.briefing` | `agentctl/briefing.py` | the Task Briefing, rendered from the queue's own facts |
| `agentctl.budget` | `agentctl/budget.py` | what a role's request costs a model's context window |
| `agentctl.builder` | `agentctl/builder.py` | the builder service |
| `agentctl.carry` | `agentctl/carry.py` | the Scheduler on the queue, which runs the skill versions the claim pinned and scans a Worker's note, so a flagged reviewer note names its flags in the reviewer section |
| `agentctl.cases` | `agentctl/cases.py` | the Public-Source Case manifest, and the screening that proves a case's own red→green |
| `agentctl.claims` | `agentctl/claims.py` | the claim classifier and its resolvers: a fact's pointer resolved against a queue row, a file at a commit or a blob, and a stored row rendered fact/unverified/unclassified |
| `agentctl.cli` | `agentctl/cli.py` | agentctl command-line entry — the human's own commands |
| `agentctl.codegraph` | `agentctl/codegraph.py` | the code graph: the pre-screen, the extraction and the path-keyed walk |
| `agentctl.codegraph_store` | `agentctl/codegraph_store.py` | the Code-Graph Snapshot: the one insert-only row a claim records, its status mapping and the one read of its bytes |
| `agentctl.config` | `agentctl/config.py` | one place resolves every knob |
| `agentctl.conflicts` | `agentctl/conflicts.py` | open Tasks that change the same file |
| `agentctl.control` | `agentctl/control.py` | the control plane's own row and its waker |
| `agentctl.cost` | `agentctl/cost.py` | what the recorded tokens cost |
| `agentctl.criteria` | `agentctl/criteria.py` | acceptance criteria with stable ids, and their tests |
| `agentctl.db` | `agentctl/db.py` | connections, the migration runner, the schema-version check |
| `agentctl.debuglog` | `agentctl/debuglog.py` | the event API |
| `agentctl.decision_proposals` | `agentctl/decision_proposals.py` | the Planner's Decision Record proposals: the entry filed as a row, and the builder's branch and pull request by the bot account |
| `agentctl.decision_store` | `agentctl/decision_store.py` | the Decision Record in the Queue: a project's opt-in and the one insert-only row per default-branch head |
| `agentctl.decisions` | `agentctl/decisions.py` | the Decision Record: one file's entries, links and the text every agent is given, read from a tree |
| `agentctl.deploys` | `agentctl/deploys.py` | the deploy record as files: the owner's targets, a request's rules, a job's steps, the audit log — the format the panel and the host's runner meet in |
| `agentctl.effects` | `agentctl/effects.py` | the durable effects: the intent a state write commits with itself, and the pump that performs each kind's one handler after that commit |
| `agentctl.endpoints` | `agentctl/endpoints.py` | the provider catalog and a profile's Endpoint Settings |
| `agentctl.evidence` | `agentctl/evidence.py` | the Evidence Package of one Task Execution |
| `agentctl.findings` | `agentctl/findings.py` | advisory Findings from a diff |
| `agentctl.forgejo` | `agentctl/forgejo.py` | the Forgejo client |
| `agentctl.gates` | `agentctl/gates.py` | the Stage gates |
| `agentctl.health` | `agentctl/health.py` | the narrow first-party health board: a name claimed once under a lease, four derived states, and the names not covered |
| `agentctl.history` | `agentctl/history.py` | the run history, queried from the events table, with each attempt's `evidence` so the view can show its flag list |
| `agentctl.interface` | `agentctl/interface.py` | the public interface of a changed file, before and after — what a refactor may not move |
| `agentctl.junit` | `agentctl/junit.py` | reading a JUnit report |
| `agentctl.images` | `agentctl/images.py` | the content address of every image this deployment builds: the sha256 of a Dockerfile, its context and its extra inputs |
| `agentctl.lesson_detector` | `agentctl/lesson_detector.py` | lessons from the pass's own facts, planned against built among them |
| `agentctl.lessons` | `agentctl/lessons.py` | the lesson store |
| `agentctl.lifecycle` | `agentctl/lifecycle.py` | the lifecycle loops |
| `agentctl.mcp_servers` | `agentctl/mcp_servers.py` | the MCP servers the Planner has |
| `agentctl.matrix` | `agentctl/matrix.py` | the red/green matrix of one Task, test by test |
| `agentctl.measures` | `agentctl/measures.py` | read-only counts for the panel's `/api/measures` route and `scripts/measures.py`: how often each Finding rule fired and over how many attempts, and the skill measures (proposals pending, versions injected, hash mismatches, cap warnings), each with its denominator |
| `agentctl.merge` | `agentctl/merge.py` | the human's merge tool and its guard: one pull request, named by its number |
| `agentctl.metrics` | `agentctl/metrics.py` | per-Task metrics, read from the queue's own columns, and the failed Tasks by group: model, infrastructure, no failed attempt, and the hint "possible Specification problem" beside them |
| `agentctl.outline` | `agentctl/outline.py` | the Project Outline |
| `agentctl.outline_refresh` | `agentctl/outline_refresh.py` | the builder keeps the outline current, and the record of the Documentation Units with it |
| `agentctl.owner_words` | `agentctl/owner_words.py` | the owner's words a `change` Task quotes: what the owner said or wrote in a Planner session, the quotation of the section `## Rule it replaces` checked word for word against it with no model, and a re-cut that becomes a `change` only on the owner's word after the re-plan |
| `agentctl.pdocs` | `agentctl/pdocs.py` | documentation units and stamps |
| `agentctl.planner_hints` | `agentctl/planner_hints.py` | the Filing Hints the Planner's filing tools answer with, computed with no model |
| `agentctl.planner_requests` | `agentctl/planner_requests.py` | the Planner asks, the builder answers |
| `agentctl.planner_tools` | `agentctl/planner_tools.py` | the board's tool functions, in one module, including the `skills` the Planner names and the one refusal for a name outside the approved library, the filing of a validated, scanned document as a proposal, and `code_graph`, the Planner's read-only tool over a project's latest Code-Graph Snapshot |
| `agentctl.probe` | `agentctl/probe.py` | one request through a profile's endpoint |
| `agentctl.profiles` | `agentctl/profiles.py` | Agent Profile validation and loader |
| `agentctl.projector` | `agentctl/projector.py` | the Forgejo projection |
| `agentctl.projects` | `agentctl/projects.py` | one file per project |
| `agentctl.proofs` | `agentctl/proofs.py` | two advisory proofs on the lines a Task changed |
| `agentctl.public_source` | `agentctl/public_source.py` | the pass's Task, its held-back grader, upstream mode's honest grading, and the run's own record |
| `agentctl.queue` | `agentctl/queue.py` | the queue store; a claim pins a Task's skill versions |
| `agentctl.replan` | `agentctl/replan.py` | the owner's re-plan of a failed Task: what may be re-planned, the facts and the message the system writes for the Planner's turn, and the owner's request to TPH that records the decision |
| `agentctl.replay` | `agentctl/replay.py` | the replay corpus and the candidate registry, which loads a pinned skill version as the live path does |
| `agentctl.reprove` | `agentctl/reprove.py` | the merge queue: a proof, renewed on today's default branch |
| `agentctl.repomap` | `agentctl/repomap.py` | the repository map the briefing carries |
| `agentctl.redstub` | `agentctl/redstub.py` | the stubbed red run: an absent implementation, made importable |
| `agentctl.regression` | `agentctl/regression.py` | the project's whole suite against a Task's base commit: its regressions, and whether one was reported |
| `agentctl.release` | `agentctl/release.py` | the release manifest and its pre-flight |
| `agentctl.reports` | `agentctl/reports.py` | the reports the Scheduler assembles from its own facts |
| `agentctl.research` | `agentctl/research/__init__.py` | the deployment's one egress |
| `agentctl.research.__main__` | `agentctl/research/__main__.py` | ``python3 -m agentctl.research`` — the reader's service entry point |
| `agentctl.research.rules` | `agentctl/research/rules.py` | the reader's rules, as pure functions |
| `agentctl.research.server` | `agentctl/research/server.py` | the ``research`` reader's HTTP surface |
| `agentctl.sandbox` | `agentctl/sandbox.py` | the Worker sandbox |
| `agentctl.setting_proposals` | `agentctl/setting_proposals.py` | a Settings Proposal: an agent asks for one setting of one project to change, the human decides, and an approval is the file write |
| `agentctl.settings` | `agentctl/settings.py` | the settings catalog and one project's resolved values: the catalog's default, the deployment's value, the project's own — and no key for a sacred gate or the seal |
| `agentctl.skill_detector` | `agentctl/skill_detector.py` | the suggestion detector, including a program Workers keep calling and the Sandbox does not have |
| `agentctl.skill_health` | `agentctl/skill_health.py` | is a skill earning its place? |
| `agentctl.verify` | `agentctl/verify.py` | check an Evidence Package without trusting who wrote it |
| `agentctl.worker_proposals` | `agentctl/worker_proposals.py` | a worker bundle's own fields, validated by `profiles.validate_fields` and `skills.validate` — a row, inert until approved |
| `agentctl.worker_registry` | `agentctl/worker_registry.py` | the Agent Profile registry, projected from the files and the approved bundles: status, provenance and the retirement seam |
| `agentctl.spec` | `agentctl/spec.py` | a Task's specification, its hash and its approved versions |
| `agentctl.spec_hint` | `agentctl/spec_hint.py` | the hint "possible Specification problem": what one refused attempt shows, what a position's failed attempts add up to, its words, and the read of the one a Task carries |
| `agentctl.skills` | `agentctl/skills.py` | the skill validator, and `text`, the scanned document whose hash is the one an approval records |
| `agentctl.stages` | `agentctl/stages.py` | the Task plan: the shape the Planner's board tools validate; `validate_plan(..., skills=...)` refuses a malformed pinned name with every other problem |
| `agentctl.starter` | `agentctl/starter.py` | the starter pull request of a new project: the request a create files, the builder's branch and pull request, and whether a commit holds its files |
| `agentctl.status` | `agentctl/status.py` | the pull channel, and `stalled`: the Tasks waiting on a cancelled or failed blocker |
| `agentctl.store` | `agentctl/store/__init__.py` | the repository port: the queue's methods as a protocol |
| `agentctl.store.port` | `agentctl/store/port.py` | `Repository`, `Port` and `PostgresRepository`, which wraps `queue` and replaces none of it |
| `agentctl.structurizr_client` | `agentctl/structurizr_client.py` | Structurizr over HTTP from Python, measured |
| `agentctl.testing` | `agentctl/testing/__init__.py` | test doubles packaged with the application |
| `agentctl.testing.fake_model` | `agentctl/testing/fake_model.py` | a scripted OpenAI-compatible server. A test double: it lets the agent loop run against canned replies with no model and no network … |
| `agentctl.textscan` | `agentctl/textscan.py` | scan model text before it re-enters a prompt |
| `agentctl.tph` | `agentctl/tph/__init__.py` | TPH, tommy's planner harness |
| `agentctl.tph.__main__` | `agentctl/tph/__main__.py` | `python3 -m agentctl.tph` |
| `agentctl.tph.compact` | `agentctl/tph/compact.py` | compaction for TPH's long sessions |
| `agentctl.tph.loop` | `agentctl/tph/loop.py` | TPH's loop: one Planner turn |
| `agentctl.tph.prompt` | `agentctl/tph/prompt.py` | the Planner's system message |
| `agentctl.tph.prune` | `agentctl/tph/prune.py` | pruning a long tool result for TPH's loop |
| `agentctl.tph.research` | `agentctl/tph/research.py` | the Planner's two research tools |
| `agentctl.tph.server` | `agentctl/tph/server.py` | the `tph` service's own HTTP surface |
| `agentctl.tph.sessions` | `agentctl/tph/sessions.py` | the Planner's session store |
| `agentctl.tph.tools` | `agentctl/tph/tools.py` | the Planner's whole tool list and its dispatch |
| `agentctl.workspace` | `agentctl/workspace.py` | the Scheduler's own Checkout: clone, branch, diff, commit, push |
| `planner_panel` | `planner_panel/__init__.py` | the panel: the human's control plane |
| `planner_panel.__main__` | `planner_panel/__main__.py` | python3 -m planner_panel — the panel's entry |
| `planner_panel.app` | `planner_panel/app.py` | the panel's router, request and response |
| `planner_panel.auth` | `planner_panel/auth.py` | one password from .env, one session cookie |
| `planner_panel.events` | `planner_panel/events.py` | the panel's live event listener |
| `planner_panel.journey` | `planner_panel/journey.py` | one click-through of the panel |
| `planner_panel.markdown` | `planner_panel/markdown.py` | a unit's Markdown as blocks |
| `planner_panel.probes` | `planner_panel/probes.py` | the panel's half of an endpoint probe |
| `planner_panel.proxy` | `planner_panel/proxy.py` | the panel's reverse proxy to TPH |
| `planner_panel.routes` | `planner_panel/routes/__init__.py` | one module per later feature |
| `planner_panel.routes.board` | `planner_panel/routes/board.py` | the board |
| `planner_panel.routes.board_messages` | `planner_panel/routes/board_messages.py` | the exchange's route |
| `planner_panel.routes.builder` | `planner_panel/routes/builder.py` | the control plane's panel side |
| `planner_panel.routes.debug` | `planner_panel/routes/debug.py` | the debug view's routes |
| `planner_panel.routes.deploy` | `planner_panel/routes/deploy.py` | the Deploy view's routes: a request filed for the host's runner, and its record read back; nothing here deploys |
| `planner_panel.routes.docs` | `planner_panel/routes/docs.py` | stale documentation in the panel |
| `planner_panel.routes.endpoints` | `planner_panel/routes/endpoints.py` | the Settings tab's routes |
| `planner_panel.routes.events` | `planner_panel/routes/events.py` | the live event stream |
| `planner_panel.routes.evidence` | `planner_panel/routes/evidence.py` | a Task's Evidence Packages, read |
| `planner_panel.routes.health` | `planner_panel/routes/health.py` | the first-party health board's read |
| `planner_panel.routes.home` | `planner_panel/routes/home.py` | the home page's one read: what needs the human, what runs, what it costs and the system's state, across every project; the pull requests to merge in the order of their Blocking Relations, each marked with what its reader reads first |
| `planner_panel.routes.lessons` | `planner_panel/routes/lessons.py` | the Lessons tab's route |
| `planner_panel.routes.mcp` | `planner_panel/routes/mcp.py` | the MCP view's route |
| `planner_panel.routes.metrics` | `planner_panel/routes/metrics.py` | the Metrics tab's routes |
| `planner_panel.routes.profiles` | `planner_panel/routes/profiles.py` | the Profile editor's routes, and the human's retirement of one |
| `planner_panel.routes.project_settings` | `planner_panel/routes/project_settings.py` | a project's settings read with their layers and saved against the revision that was read, and the review of what agents proposed |
| `planner_panel.routes.projects` | `planner_panel/routes/projects.py` | new and archived projects, written as files |
| `planner_panel.routes.release` | `planner_panel/routes/release.py` | the Release view's two routes: the release in force and its smoke, and one request the builder answers |
| `planner_panel.routes.replay` | `planner_panel/routes/replay.py` | the replay runs and the promotion gate |
| `planner_panel.routes.skills` | `planner_panel/routes/skills.py` | skill review in the panel; a stored proposal is re-scanned on read and answered with its flag list |
| `planner_panel.routes.task_messages` | `planner_panel/routes/task_messages.py` | a Task's Agent Messages as the message gate recorded them, and the human's note for the next execution |
| `planner_panel.routes.tasks` | `planner_panel/routes/tasks.py` | the Task view (with the approved skills the Planner named, what an unnamed Task takes, an attempt's Failure-Report flags, and what the Task replaces) and the human's Task actions, the go for a plan and the end of one |
| `planner_panel.routes.worker_proposals` | `planner_panel/routes/worker_proposals.py` | the Worker proposals view: one bundle, every part and its outcome, the diff, the human's two decisions, and deprecation beside retirement with the name's history and the one control the state allows |
| `planner_panel.server` | `planner_panel/server.py` | the panel's HTTP server |
| `planner_panel.skills_volume` | `planner_panel/skills_volume.py` | the approved Planner skills' one writer |
| `planner_panel.static` | `planner_panel/static.py` | the static shell |

## Routes

| Method | Path | Module |
|---|---|---|
| GET | `/api/tasks/<id>` | `planner_panel/routes/tasks.py` |
| POST | `/api/tasks/<id>/release` | `planner_panel/routes/tasks.py` |
| POST | `/api/tasks/<id>/requeue` | `planner_panel/routes/tasks.py` |
| POST | `/api/tasks/<id>/cancel` | `planner_panel/routes/tasks.py` |
| POST | `/api/tasks/<id>/prove` | `planner_panel/routes/tasks.py` |
| POST | `/api/tasks/<id>/revise` | `planner_panel/routes/tasks.py` |
| POST | `/api/tasks/<id>/edit` | `planner_panel/routes/tasks.py` |
| POST | `/api/tasks/<id>/unlink` | `planner_panel/routes/tasks.py` |
| POST | `/api/tasks/<id>/approve` | `planner_panel/routes/tasks.py` |
| POST | `/api/tasks/<id>/stop` | `planner_panel/routes/tasks.py` |
| POST | `/api/tasks/<id>/replan` | `planner_panel/routes/tasks.py` |
| GET | `/api/planning/sessions/<session>/tasks` | `planner_panel/routes/tasks.py` |
| POST | `/api/planning/sessions/<session>/approve` | `planner_panel/routes/tasks.py` |
| POST | `/api/planning/sessions/<session>/release` | `planner_panel/routes/tasks.py` |
| POST | `/api/planning/sessions/<session>/go` | `planner_panel/routes/tasks.py` |
| POST | `/api/planning/sessions/<session>/cancel` | `planner_panel/routes/tasks.py` |
| GET | `/api/builder` | `planner_panel/routes/builder.py` |
| POST | `/api/builder/<slug>/control` | `planner_panel/routes/builder.py` |
| GET | `/api/release` | `planner_panel/routes/release.py` |
| POST | `/api/release/rollback` | `planner_panel/routes/release.py` |
| GET | `/api/home` | `planner_panel/routes/home.py` |
| GET | `/api/deploy` | `planner_panel/routes/deploy.py` |
| POST | `/api/deploy` | `planner_panel/routes/deploy.py` |
| POST | `/api/deploy/refresh` | `planner_panel/routes/deploy.py` |
| GET | `/api/deploy/jobs/<id>` | `planner_panel/routes/deploy.py` |
| POST | `/api/deploy/jobs/<id>/cancel` | `planner_panel/routes/deploy.py` |
| GET | `/api/projects` | `planner_panel/routes/board.py` |
| POST | `/api/projects` | `planner_panel/routes/projects.py` |
| DELETE | `/api/projects/<slug>` | `planner_panel/routes/projects.py` |
| GET | `/api/board` | `planner_panel/routes/board.py` |
| GET | `/api/metrics` | `planner_panel/routes/metrics.py` |
| GET | `/api/metrics/planner` | `planner_panel/routes/metrics.py` |
| GET | `/api/measures` | `planner_panel/routes/metrics.py` |
| GET | `/api/cost` | `planner_panel/routes/metrics.py` |
| GET | `/api/health` | `planner_panel/routes/health.py` |
| GET | `/api/lessons` | `planner_panel/routes/lessons.py` |
| GET | `/api/events/stream` | `planner_panel/routes/events.py` |
| GET | `/api/profiles` | `planner_panel/routes/profiles.py` |
| GET | `/api/profiles/<name>` | `planner_panel/routes/profiles.py` |
| PUT | `/api/profiles/<name>` | `planner_panel/routes/profiles.py` |
| POST | `/api/profiles/<name>/retire` | `planner_panel/routes/profiles.py` |
| POST | `/api/profiles/<name>/unretire` | `planner_panel/routes/profiles.py` |
| GET | `/api/debug/executions` | `planner_panel/routes/debug.py` |
| GET | `/api/debug/executions/<task>/<epoch>` | `planner_panel/routes/debug.py` |
| GET | `/api/debug/blob` | `planner_panel/routes/debug.py` |
| GET | `/api/debug/why/<task>` | `planner_panel/routes/debug.py` |
| GET | `/api/evidence/<task>` | `planner_panel/routes/evidence.py` |
| GET | `/api/evidence/<task>/<epoch>/manifest` | `planner_panel/routes/evidence.py` |
| GET | `/api/evidence/<task>/<epoch>/package.tar.gz` | `planner_panel/routes/evidence.py` |
| GET | `/api/skills/suggestions` | `planner_panel/routes/skills.py` |
| GET | `/api/skills/proposals` | `planner_panel/routes/skills.py` |
| GET | `/api/skills/proposals/<id>` | `planner_panel/routes/skills.py` |
| POST | `/api/skills/proposals/human` | `planner_panel/routes/skills.py` |
| POST | `/api/skills/proposals/<id>/approve` | `planner_panel/routes/skills.py` |
| POST | `/api/skills/proposals/<id>/reject` | `planner_panel/routes/skills.py` |
| GET | `/api/skills` | `planner_panel/routes/skills.py` |
| GET | `/api/skills/stocktake` | `planner_panel/routes/skills.py` |
| POST | `/api/skills/<id>/verdict` | `planner_panel/routes/skills.py` |
| POST | `/api/skills/<id>/retire` | `planner_panel/routes/skills.py` |
| POST | `/api/skills/suggestions/<id>/dismiss` | `planner_panel/routes/skills.py` |
| POST | `/api/skills/reopen` | `planner_panel/routes/skills.py` |
| POST | `/api/skills/suggest` | `planner_panel/routes/skills.py` |
| GET | `/api/docs/units` | `planner_panel/routes/docs.py` |
| POST | `/api/docs/refresh` | `planner_panel/routes/docs.py` |
| GET | `/api/docs/page` | `planner_panel/routes/docs.py` |
| GET | `/api/docs/search` | `planner_panel/routes/docs.py` |
| GET | `/api/projects/<slug>/architecture` | `planner_panel/routes/docs.py` |
| GET | `/api/projects/<slug>/codegraph` | `planner_panel/routes/docs.py` |
| GET | `/api/projects/<slug>/decisions` | `planner_panel/routes/docs.py` |
| GET | `/api/replay` | `planner_panel/routes/replay.py` |
| POST | `/api/replay/promote` | `planner_panel/routes/replay.py` |
| GET | `/api/endpoints` | `planner_panel/routes/endpoints.py` |
| PUT | `/api/endpoints/<profile>` | `planner_panel/routes/endpoints.py` |
| POST | `/api/endpoints/<profile>/reset` | `planner_panel/routes/endpoints.py` |
| PUT | `/api/providers/<name>` | `planner_panel/routes/endpoints.py` |
| GET | `/api/mcp` | `planner_panel/routes/mcp.py` |
| GET | `/api/board-messages` | `planner_panel/routes/board_messages.py` |
| GET | `/api/worker-proposals` | `planner_panel/routes/worker_proposals.py` |
| GET | `/api/worker-proposals/<id>` | `planner_panel/routes/worker_proposals.py` |
| POST | `/api/worker-proposals/<id>/approve` | `planner_panel/routes/worker_proposals.py` |
| POST | `/api/worker-proposals/<id>/reject` | `planner_panel/routes/worker_proposals.py` |
| POST | `/api/worker-proposals/<id>/deprecate` | `planner_panel/routes/worker_proposals.py` |
| POST | `/api/worker-proposals/<id>/undeprecate` | `planner_panel/routes/worker_proposals.py` |
| GET | `/api/projects/<slug>/settings` | `planner_panel/routes/project_settings.py` |
| PUT | `/api/projects/<slug>/settings` | `planner_panel/routes/project_settings.py` |
| GET | `/api/settings/proposals` | `planner_panel/routes/project_settings.py` |
| POST | `/api/settings/proposals/<id>/approve` | `planner_panel/routes/project_settings.py` |
| POST | `/api/settings/proposals/<id>/reject` | `planner_panel/routes/project_settings.py` |
| GET | `/api/tasks/<id>/messages` | `planner_panel/routes/task_messages.py` |
| POST | `/api/tasks/<id>/note` | `planner_panel/routes/task_messages.py` |

## Tests

This index names the modules under the two packages, so a test file gets no row in the table
above — `scripts/check_module_index.py` refuses a row that names a file which is not a module
there. The gate seams' standing control is one such file:

- `tests/test_gate_canary.py` — one assembled canary per gate seam (`paths`, `protected`,
  `frozen`, `parse`, `size`, `report`), each driving `carry.carry` with a planted defect and
  asserting the Task fails on that gate, in its one draft pull request, with
  `sorry/reports/<id>.md` on the branch.
