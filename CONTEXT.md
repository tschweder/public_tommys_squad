# tommy's squad — glossary

tommy's squad is a self-hosted orchestrator that distributes coding work to models running in sealed sandboxes and lets nothing reach a target project without explicit approval. This file fixes the words the code, the panel and the other documents use. Each entry gives the meaning and the words to avoid for it, because using a near-synonym is how two people end up talking about different things.

## Language

**Agent Profile**:
A named configuration of role, system prompt, permitted tools and limits (turns, time) for one Stage type. Exists as a file, never as a process. Its model is named by its Endpoint Settings, kept beside it and never committed; without them the Workers' deployment default serves it.
_Avoid_: agent (on its own), bot, persona

**Provider**:
A described model service — its wire protocol, public address, key variable, reasoning spelling and parameter rules, and how its server reuses a prompt it has read (its prefix cache) — from the committed catalog or added by the human as a custom provider. Names no model. A self-hosted provider names no address; its Endpoint Settings give one.
_Avoid_: vendor, backend, route

**Endpoint Settings**:
The provider, model, and optional base URL, key variable, temperature, reasoning level, context window, maximum output, request timeout, briefing form and locality one Agent Profile or the Planner uses, kept in `profiles/endpoints/`, never committed, and resolved before every model request. Saved only after a Capability Probe passed.
_Avoid_: model config, connection, route

**Capability Probe**:
The one request the builder sends through Endpoint Settings before they are saved, and what it learned: whether the model answered, whether it called the tool in the expected format, the context window the server serves, and whether the Agent Profile's own floor fits it. A model that cannot serve the profile is refused with a warning.
_Avoid_: health check, ping

**Worker**:
One attempt at one Worker position of a Stage: the agent loop the builder runs for an Agent Profile, plus the Sandbox its tool calls execute in. Handles exactly one piece of work and carries no state between attempts.
_Avoid_: agent, instance

**Sandbox**:
The container a Worker's tool calls execute in: no network, no host mounts, no `.git`, no credentials; created for one attempt and destroyed afterwards.
_Avoid_: VM, jail, workspace (as a synonym)

**Workspace**:
The files of one Worker attempt — the tracked files of its starting commit, copied into the Sandbox's `/workspace` and copied back out when the Worker stops.
_Avoid_: checkout, clone

**Checkout**:
The Scheduler's own clone of a Target Project for one Task, where it imports a Worker's files, judges them, commits and pushes. No Worker ever sees it.
_Avoid_: workspace, working copy

**Planner**:
The role that decomposes work into Tasks and writes their content, in an interactive session a human drives. It acts only inside a turn the human starts — a message, an answer, or the owner's Re-plan of a failed Task. It may help the human review; it never releases, merges or approves.
_Avoid_: architect, master agent, orchestrator

**TPH**:
Tommy's planner harness: the service and the code in this repository that run the Planner's sessions — its loop, its session store, its tool calls and the stream the panel's Planning view shows. It has no upstream and holds no repository, token or socket .
_Avoid_: DSH, DeepSeek Harness (the harness it replaced), the planner (for the service)

**Tool Group**:
A set of the Planner's tools that TPH offers together. Every session offers the default set — the board's planning tools and the two tools that end a turn, `reply` and `ask_user_question`; a session of a project with `architecture.enabled` also offers the architecture tools; web research and the tools that propose skills, Workers and settings are groups the owner switches on for one session in the Planning view. Every tool is in exactly one group, and the board's MCP door serves all of them.
_Avoid_: tool set (for one group), permission, mode

**Filing Hint**:
A sentence one of the Planner's filing tools answers with, among its warnings, computed with no model from what the builder holds: the existing tests of the modules a Task changes, a new path no Documentation Unit covers, a path no element of the Architecture Model covers, a plan's long chain of Blocking Relations, an open Task that changes the same file. It refuses nothing; a hint that cannot be computed is absent.
_Avoid_: lint, check, suggestion (that is a Skill Suggestion)

**Project Outline**:
A Target Project's structure at one commit of its default branch — paths and sizes, top-level names, the test layout, manifests and HTTP routes — rendered by the builder with no model and read by the Planner. It holds no file bodies.
_Avoid_: repo map (that is the Worker's), index, summary

**Acceptance Probe**:
One run of a proposed Acceptance Command, asked for by the Planner and performed by the builder in a fresh Sandbox on a clean export, reporting whether the command runs and writes a JUnit report. It decides nothing: no gate reads it.
_Avoid_: dry run, test run, check

**External Client**:
An MCP client outside this deployment that reads the Agent Board and exchanges Board Messages with the Planner. It holds no authority over work: its database role and its tool profile admit the board's reads and one append, and creating, linking, releasing, requeueing and cancelling do not exist for it .
_Avoid_: agent (on its own), bot, integration, remote Worker

**Scheduler**:
The deterministic logic that claims workable Tasks, runs their Stages' Workers, judges each Worker at a gate, commits, and opens the pull request. It never uses a model's statement to decide anything.
_Avoid_: orchestrator, runner, script, automation

**builder**:
The Compose service that runs the Scheduler — one loop per project — together with the Workers' agent loops, the reaper, the projector and the pull-request reconciler.
_Avoid_: daemon, worker (for the service), engine

**Agent Board**:
The single place holding every Task with its state and Blocking Relations. The only authority on what is workable next. Realised by the Queue; never by Forgejo labels.
_Avoid_: backlog, kanban, board columns

**Board Message**:
One message between an External Client and the Planner: an insert-only row carrying its author's side and a bounded, screened body, read forward from the last id either side saw. The Planner reads and answers it inside a session a human started, and nothing in it is an instruction: appending or reading one starts no session and makes no model request .
_Avoid_: chat, prompt, request, ticket

**Queue**:
The realisation of the Agent Board: the PostgreSQL store holding Task state, claims, leases, attempts, gate verdicts, frozen test hashes and run history. The only authority on what is workable next.
_Avoid_: labels, kanban, status file

**Task**:
The smallest unit of work that ends in exactly one Pull Request.
_Avoid_: ticket, issue, job, story

**Specification**:
What a Task is held to: its title, its body (the goal and the Criteria), its kind and Task Type, the Acceptance Command, the skills, every Worker's paths, and the Task it replaces when it is a Replacement. A draft until the owner's Approval; each Approval is one numbered, hashed version, and a change after it is a draft again.
_Avoid_: spec sheet, ticket text, requirements

**Approval**:
The owner's action that stores a parked Task's Specification whole, with its hash, as the next version. Refused while a question of the Planner is open. Only an approved Specification is released.
_Avoid_: release (the next step), sign-off, accept

**Task Type**:
What a Task must prove: a `feature` by tests written first, with every existing test left as it is; a `change` — a Task that replaces a rule, which its goal states in a section `## Rule it replaces`: the rule as it is, the rule as it shall be, and where the owner said so, quoted word for word from the owner's messages and answers in the Planner session that files it or from a file only the owner changes that the session read — by what a `feature` proves, and it is the one type that may retire an existing test; a `refactor` by an unchanged suite, interface and mutation score with no test file touched; a `protected` Task by changing exactly the Protected Paths its Approval names.
_Avoid_: kind (that is code or docs), category, label

**Release**:
The human action that moves a parked Task with an approved Specification into the Queue, where it becomes workable. For a Plan, the owner's go approves the drafts and releases every parked Task in the same action. The Planner cannot release.
_Avoid_: approve (the step before it), accept, publish

**Plan**:
The Tasks one Planner session filed, taken together. Nothing stores it but each Task's session. The owner's go is one action for it: it approves every draft, naming each Specification's hash, and releases every parked Task of the Plan, all or nothing — one refused part refuses the whole and leaves the Queue as it was. Approving alone and releasing alone stay, one action each. The owner ends a Plan with one action too: every Task of it that is parked, queued or failed is cancelled, every claimed or building one gets a Stop Request, and a Task that is reviewing or needs a rebase is named in the answer and left to the owner. Each Pull Request is merged by the owner's own action for that Pull Request, after reading it, and a blocked Task starts when its blocker is merged. A failed Task of a Plan goes back to the Planner by the owner's Re-plan. Each Task is still approved, released, guarded and merged by itself.
_Avoid_: batch, epic, stack; Task plan (that is one Task's Stages and Workers)

**Task Execution**:
One claim of a Task, identified by the Task and its claim epoch. Events are correlated by it.
_Avoid_: run, job

**Stop Request**:
The human's request to end one Task Execution of a claimed or building Task, bound to its claim epoch and kept as a row whether it was granted or not. The Scheduler reads it at the next Worker boundary — never inside a Worker's turn — and ends the execution: the Task is `cancelled` with no Pull Request, the attempt that would have run is an infrastructure outcome, and the Evidence Package names who stopped it before which Worker. A request for an epoch the Task no longer runs does nothing; the Planner cannot file one. The owner's release of a Replacement and the end of a Plan file one, for the current epoch, for a running Task they end; the owner's cancel of a claimed or building Task is answered with the offer of one for the epoch shown, not with a bare refusal.
_Avoid_: kill, abort, cancel (for a running Task), pause (that holds and resumes)

**Replacement**:
A parked Task that names one Task of its own project that it replaces. The Planner files it when it re-cuts that Task — whole, or into parts, each of them a Replacement — and names it then, and the name is part of the Specification. Nothing changes until the owner releases the Replacement, alone or in the go for its Plan; then, in the same transaction, the replaced Task is cancelled — or, while it runs, gets a Stop Request — and every Task that waited on it waits on every Replacement of it instead. A replaced Task that is reviewing, needs a rebase or is done refuses the release.
_Avoid_: successor, supersede; a re-cut is the Planner's act of filing one, not the Task

**Re-plan**:
The owner's action on a failed Task that a Planner session filed, offered beside requeue: one turn starts in that session — a new session of the same project when it is archived — whose first message the system writes and the owner does not type: the Task, how each failed attempt ended in the Scheduler's words, the Failure Report's facts, the hint "possible Specification problem" where there is one, and the Tasks that wait on it, with what a model wrote marked as untrusted text. In that turn the Planner may file the re-cut as Replacements without first asking for a yes, and still asks when it cannot tell what the owner wants; a Replacement of a failed Task of another type is a `change` only once a message or an answer of the owner stands in the session after the Re-plan. It is refused while a turn of that session runs, while a question of the Planner there is open, or while a Replacement of the Task waits for the owner's go. It moves no Task and grants the Planner nothing: only the owner's go on a Replacement cancels the failed Task. One decision of the owner.
_Avoid_: retry, re-run, requeue (that runs the same Specification again), escalate

**Attempt**:
One try of one Worker position. A position gets a bounded number of attempts, and every attempt starts from the same commit.
_Avoid_: retry (as a noun), run

**Stage**:
A segment of a Task with a fixed role — test, implementation and report in a code Task, docs and report in a Docs Task — carried out by one or more Workers in list order. Every Stage of a Task works on the same branch. The Workers the Scheduler runs outside the plan once a code Task's implementation is green — the Mutation Worker, the Model Worker, then the Docs Worker — run where the report Stage begins, before its own Workers.
_Avoid_: step, phase, pass

**Reporter**:
The Worker running the final Stage of every Task. Reads the diff, the logs and the Acceptance Command output, and writes the Pull Request description. Never edits code.
_Avoid_: summariser, snitch, reviewer

**Failure Report**:
The written record of a Task that did not reach green, committed to the Task's branch so it travels with the Pull Request, and handed to the next attempt of a failed Worker as context. When every failed attempt of the position whose budget ran out repeated the same pattern — a `feature` that changed or removed an existing test, every test of the Task green while the same existing tests are red, or the same Criterion without a test — the Scheduler adds the hint "possible Specification problem" in a section of its own: computed from the gates' own results with no model, stored on the Task with what it rests on, worded as a possibility that may also be a mistake the Worker repeated, and told to the Workers of the Task's next execution. It changes no retry, budget, state or class.
_Avoid_: apology file, error log, postmortem; spec failure, Specification error (the hint is a possibility, not a class)

**Success Report**:
The form filled for a Task that reached green, used as the Pull Request body. Assembled by the Scheduler from facts it holds; the model contributes exactly one free-text line — the note.
_Avoid_: summary, changelog, description

**Task Briefing**:
The self-contained instruction package a Worker receives: the goal, the paths it may change, the frozen and protected paths it may not, the Acceptance Command, conventions, the binding rules in Worker terms, the approved Skills for its Stage, and — on a later attempt — the previous attempt's Failure Report; a test Worker of a Task the Proof Run refused in an earlier execution also reads that gate's sentences, each naming a test. A Worker receives nothing else. Its compact form, for a model with a small context window, leaves out the Skills, the repository map and the Architecture Excerpt, and gives of the previous report only the gate's lines, the first failing assertion the report quotes and the diff stat of what that attempt changed; one that does not fit the window is a configuration error.
_Avoid_: prompt, context, spec

**Stall**:
The end of an attempt the agent loop decides from its own facts: the Worker repeated itself three times while nothing changed. Its stop reason is `stalled`, and beside it its kind — `same-call` (the identical call in a row), `same-result` (a `run` answering the same with no write between), `re-read` (the same file and range read and answering the same, with no write to that file between) or `re-sent-edit` (the same write or edit in a row, or the same edit refused). The repetition before the last is answered with the Scheduler's one-line warning. A stall is a model failure and never the model's own words.
_Avoid_: stuck, loop detection, Stalled Task (that is a Task waiting on a dead blocker)

**Blocking Relation**:
A directed dependency between two Tasks: the blocked Task is not workable until the blocker is `done`.
_Avoid_: dependency, blocker, precondition

**Stalled Task**:
A parked or queued Task with a blocker that is `cancelled` or `failed`, so it will never be workable as it stands. Nothing releases it by itself; the human unlinks the relation, cancels the Task, or releases a Replacement of the dead blocker, which moves the relation to it. The Planner may unlink only while the Task is parked: a queued Task with no blocker left would start at once.
_Avoid_: stuck, orphaned, deadlocked

**Acceptance Command**:
A code Task's one machine-runnable command, which writes a JUnit report: it must fail after the tests are written and pass after the implementation. Written by the Planner, stored in the Queue, run by the Scheduler in a fresh Sandbox on a clean copy of the commit under judgment.
_Avoid_: test, check, validation

**Frozen Test Set**:
The test files a passing test gate recorded, by content hash. Immutable for the rest of the Task; every later gate and the merge guard compare against the recorded hashes. Two things extend it: a Cross-check and the Mutation Worker each append tests to a frozen file — what was frozen stays a prefix of it — and the file as it then stands is the frozen one.
_Avoid_: locked tests, golden files

**Protected Paths**:
Runner-configuration files an implementation Worker may not change — unless the Task is of type `protected` and its Approval names them — the built-in defaults (`DEFAULT_PROTECTED_PATHS` in `agentctl/projects.py`: test-runner and build configuration such as `pytest.ini`, `conftest.py`, `pyproject.toml`, `package.json`) plus the project's own list. The Planner reads what the project's own list protects, and not the built-in defaults.
_Avoid_: read-only files

**Review Gate**:
The point where a Task's result waits for the human: its Pull Request. The Planner may help review; only the human merges.
_Avoid_: approval, check, sign-off

**Pull Request**:
The request to merge a branch into a target project's main line. The technical carrier of the Review Gate. Merging is user-only: the Scheduler opens the pull request and prepares the review; the user performs the merge.
_Avoid_: push request, merge request

**Projection**:
The issues the builder writes into a Target Project's Forgejo repository from Queue state, so a human can browse a board. Write-only: nothing reads it to decide anything.
_Avoid_: board (for the issues), mirror, sync

**Bot Account**:
The Forgejo identity the builder uses: it pushes Task branches, opens pull requests and writes the Projection. Branch protection refuses its merges.
_Avoid_: service user, agent account

**User Account**:
The human's Forgejo identity — the only one allowed to merge into, or push to, a Target Project's default branch.
_Avoid_: admin (on its own), owner

**Skill**:
One Markdown file of guidance for Workers or the Planner, approved by the human and kept in the Queue as immutable versions. It grants nothing: no tool, path, network access or credential.
_Avoid_: rule (on its own), plugin, prompt

**Skill Suggestion**:
Evidence that a pattern repeats — from the Scheduler's facts, the Planner or the human — with a proposed scope and no skill text. One kind proposes no Skill: a program Workers kept asking the Sandbox for and it did not have, as the Sandbox's shell named it, in three attempts across two Tasks of one project within thirty days. It installs nothing — the human adds the program to the project's overlay image himself — and dismissing it keeps the program from being suggested again until the human reopens it.
_Avoid_: idea, ticket, tool request, wish

**Skill Proposal**:
The text of a new Skill or a new version, drafted by the Planner at the human's request and waiting in the Queue for the human's decision. Never loadable.
_Avoid_: draft skill, pending skill

**Documentation Unit**:
A Markdown file in a Target Project's docs directory that documents the source paths its front matter covers, and carries a Stamp and a status. The unit itself stays in that project's repository. The Queue keeps a record of each unit — its text and its status — which the panel reads it from; that record follows the default branch: the builder reads it from each new head, so a branch that was never merged changes nothing in it. A new unit is created by a Docs Task, or by the Docs Worker of a code Task that names it with its path and the globs it covers, as part of the Specification.
_Avoid_: page, doc (on its own)

**Stamp**:
The sha256 over the paths and contents a Documentation Unit covers, written only by the Scheduler. A unit is stale when its recomputed Stamp differs.
_Avoid_: version, timestamp

**Changelog Fragment**:
One file per Task in a Target Project's docs directory, written by the Scheduler from its own facts.
_Avoid_: changelog entry

**Docs Task**:
A Task that rewrites or creates Documentation Units: a docs Stage and a report Stage, no test Stage and no Acceptance Command, and a path gate that admits only the units it names. It is how a unit stale for another reason than a code Task's own change — a commit of the owner, a refresh that failed — is brought up to date, and how a unit is created or split outside a code Task.
_Avoid_: docs job, refresh run

**Docs Worker**:
The Worker a code Task of a project with documentation runs once its implementation is green, outside the plan, on the `docwriter` profile, when the Task's change moved the Stamp of a Documentation Unit or the Task names a new unit. Its path gate admits exactly those unit files; the Scheduler stamps what it wrote and writes the front matter itself, and its commit is part of the Task's pull request. Its failure never fails the Task: the units stay stale, and the pull request says at its top which and why. A Task that makes no unit stale and names none runs no Docs Worker.
_Avoid_: doc writer (that is the profile), docs Stage (that is a Docs Task's), refresh run

**Architecture Model**:
The one Structurizr DSL workspace an opted-in Target Project keeps in its own repository, mapping C4 elements to source paths through `tomsquad.paths`. It holds only what was merged, and it is written in three ways: by the owner's own commit, by the owner's merge of a Task's pull request in which the Model Worker added to it, and — empty — by the owner's merge of the project's Starter Pull Request. A Protected Path for every Worker but the Model Worker, which may only add; changing or removing what exists is the owner's own commit.
_Avoid_: architecture doc, diagram, C4 file

**Starter Pull Request**:
The one pull request the builder opens with the Bot Account in a project created with documentation and an Architecture Model switched on — every project created from the panel's New project or the operator's `create_project` — adding the docs directory and an empty Structurizr workspace at the model's path. The owner merges it or closes it. Until a section's files are on the default branch, the project runs as one without that section: no Architecture Snapshot, so no excerpt, no Model Worker and no architecture Finding; no changelog fragment and no Docs Worker. The Task view says that it is waiting, or that it was closed unmerged. Whether it was merged is read from the files at each new default-branch head and at each Task's starting commit, never kept as a flag. A project that never asked for one — every project created before, every file written by hand — is unchanged.
_Avoid_: bootstrap PR, init PR, setup pull request

**Architecture Snapshot**:
The Scheduler's parse of the Architecture Model at a Task's starting commit, or the builder's at a new default-branch head (a row of no Task, so the Planner sees the model before the first claim), recorded in the Queue with a status. Evidence: it decides no gate, retry or state; a valid snapshot decides only whether a code Task runs the Model Worker.
_Avoid_: model cache, parsed model

**Model Worker**:
The Worker a code Task of a project with an Architecture Model runs once its implementation is green, outside the plan, on the `modelwriter` profile, after the Mutation Worker and before the Docs Worker, when the Task added a file no element covers or an import the model has no relationship for, or states an Intended Architecture; its briefing carries the identifiers the Task stated, so it uses them. It is never the Worker that wrote the implementation, and it hears none of the implementation Workers' notes. Its path gate admits the model's file and nothing else. Its gate uses no model: the text passes the pre-screen and parses, the change only adds — every element, path glob and declared relationship of the model it started from is in the new one unchanged, while an Implied Relationship that a relationship the Worker declared changed or took away is neither removed nor altered — and every file the Task added is covered. The pull request shows Planned Against Built at its top and the model's diff. Its failure never fails the Task: the model stays as it was, and the pull request says at its top that it was not updated and why.
_Avoid_: model writer (that is the profile), architecture Worker, model update Stage

**Intended Architecture**:
What a code Task states it is meant to add to the Architecture Model, given by the Planner when it files or updates the Task: elements, each by its identifier (its name in the model), the element it stands in and the path globs it maps, and relationships, each by its two ends. It is rendered into the Task's body under its own heading, so every Worker reads it and the owner approves it with the Specification; a goal cannot forge it. An existing element it names must be in the project's latest Architecture Snapshot, or the filing is refused with the identifiers that exist. It is never written into the model: the model holds only what was merged.
_Avoid_: planned model, target architecture, architecture plan

**Planned Against Built**:
Three lists, computed with no model from a Task's Intended Architecture and the difference between the Architecture Model before and after its Model Worker: planned and built, built but not planned, planned but not built. Elements are matched by identifier, relationships by their two ends; without a statement every addition is built but not planned. An Implied Relationship takes no part in the lists: what was built is what the model declares beyond what the model before it declared, so one the model before held only as implied and a Worker now declares was built. The lists stand at the top of the pull request, are kept with the Model Worker's attempt and in the Evidence Package, are computed again by `verify` and the merge queue, and are read by the lesson detector. Data to learn from: they decide nothing.
_Avoid_: plan drift, architecture diff

**Implied Relationship**:
A relationship the parser of the Architecture Model adds that the model's text does not declare: from a declared relationship that starts or ends inside a system it implies one between what contains its ends — `person -> container` gives `person -> system`, `container -> person` gives `system -> person` — unless one is there already, and links it to the declared one. The normalised graph marks it. It is in none of the lists of Planned Against Built, in no Lesson and never among what a Model Worker added, and the Model Worker's gate does not hold it: a relationship the Worker writes above the person's first one changes its description, and that is no alteration. An `architecture-dependency` Finding counts it as the model allowing that use. A graph stored before the mark existed carries none and reads every relationship as declared, so a package sealed then is read as it was, and a snapshot recorded then holds a Model Worker to it as before.
_Avoid_: derived relationship, inferred relationship, hidden relationship

**Architecture Excerpt**:
The capped text a Worker's Task Briefing carries from the Architecture Snapshot: the elements its paths meet and their one-hop relationships, rendered without a model.
_Avoid_: blast radius (as a noun), architecture context

**Decision Record**:
The one Markdown file an opted-in Target Project keeps in its own repository for its decisions, each entry with a link to the place the decision lives. Every Worker's Task Briefing and the Planner's system message carry its text, and the links are checked without a model. Written by the human — by a commit, by merging the pull request the builder opens for an entry the Planner proposed, or by a `protected` Task; a Protected Path for every Worker.
_Avoid_: wiki, ADR folder, glossary, memory, single source of truth (say what it is)

**Evidence Package**:
The sealed record of one Task Execution, whatever its end: every model request and reply, tool result, gate verdict and gate output in the order they happened, hash-chained, with the specification, the configuration, the JUnit reports, the image's id and the Task's commits, under one root the Pull Request repeats. Checked by `verify` with Docker and git alone; it decides nothing in the Scheduler.
_Avoid_: log, audit trail, debug dump (that is the sink's), proof (on its own)

**Red/Green Matrix**:
One row per test of a Task, a parametrized test case by case: whether the Task added it, retired it or left it as it was, and how it ended on the base commit, in the red run, in the stubbed red run and in the green run. Read by four rules — a new test and a changed one are red (a run collected it and it ended in a failure or an error: at an assertion or by a crash, and the row keeps which; one that passed in either run, was skipped and failed no assertion in the other, or sits in a file no run could collect is not), a new test and a changed one are green, an existing test is green after — and before, unless it failed on the base commit: kept as it was, it is then a Repaired Test when it passes after, and refused, with the way past it, when it does not — and only a Task of type `change` retires a test: in any other Task an existing test that was changed or is gone is refused by name — where the red and green verdicts only count.
_Avoid_: test report, coverage, results table

**Retired Test**:
An existing test — one the base commit's run held — that a Task's test Stage changed or removed; of a parametrized test, the one case whose own entry or whose function changed, and not the cases beside it. Only a Task of type `change` may retire a test. A changed one stays under its name in a new form, which must be red and then green like a new test; a removed one is gone. A test that reads differently only because a helper, fixture or constant it uses was edited is retired too. The Scheduler keeps each with the text it had on the base commit, and holds each to the Proof Run: retired with need, it fails unchanged on the new implementation. A test that failed on the base commit is not retired on the Proof Run alone: removed, it is refused; changed, its new form holds it.
_Avoid_: deleted test, obsolete test, old test, replaced test

**Repaired Test**:
An existing test that failed on the base commit — an owner's commit can turn one red before any Task begins — and that kept its text in the Task, still failed in the red run (the plain one, where it holds the test) and passes after the implementation. The matrix accepts it in every Task it reads, the Evidence Package lists it (`tests.repaired`) and the pull request names it at its top; a Task of type `refactor` or `protected` whose suite holds such a test is still refused by the gate `suite`, which asks for a whole suite that was green on the base commit. One that still fails after the implementation is refused at the green gate, and the refusal names it and the way past a test no implementation can make pass — one that pins a file the owner changed by its hash: its file is left out of the Acceptance Command. A test that failed on the base commit is never removed where the matrix is read; a Task of type `change` may change it, and its new form must fail before the implementation and pass after it, as every changed test. A package sealed before such a test counted names none, and is read by the rule before: every existing test green before the Task.
_Avoid_: fixed test, healed test, red test (on its own)

**Proof Run**:
The Acceptance Command run once more after an implementation gate passed, with no model: on the green commit, with the base commit's version of every test file it ran there put over it. Every Retired Test must fail in it, at an assertion or by a crash; a test its file's missing names kept from being collected is read from the same run made with those names stubbed. One that still passes was retired without need, and the gate `proof-run` refuses the Task with its name; of a test that failed on the base commit it proves nothing, and one such test that was removed is refused by it too — a refusal no further implementation attempt can change, so none is made, and the owner's requeue is the way back to the test Stage. It follows no setting: whatever the Scheduler knows to be retired is held to it.
_Avoid_: proof (on its own — that is the Merge Queue's, or an Evidence Package), regression run (that is the whole suite's), old-tests run, retired gate, change gate (the gate `change` refuses a Task that changed no file)

**Stubbed Red Run**:
The red run made once more with the implementation's missing modules and names stubbed, when the plain red run left a new test uncollected or crashed: a file that could not import is collected, a test that passes on an implementation that does nothing is found, and a test that crashed in the plain run and fails an assertion here counts as red at an assertion. It proves red and never green.
_Avoid_: mock run, dry run

**Criterion**:
One acceptance criterion of a Task with its stable id (K1, K2, …), written into the Task's body. A test proves it by carrying the id in its name.
_Avoid_: requirement, bullet, AC (on its own)

**Holdout Suite**:
A second set of tests for one Task, written from the specification by a Worker that never saw the implementation and that no other Worker sees; run by the Scheduler after green, as a hint.
_Avoid_: hidden tests (for the benchmark's), second review, acceptance tests

**Cross-check**:
A Worker of a code Task's report Stage, named by its profile and standing before the reviewer and the Reporter, that runs once the implementation is green: it tries inputs the Specification allows against the running implementation and appends what the implementation gets wrong, as tests, to the Task's own test files. Each appended test must fail on the implementation as it is, at an assertion or by a crash — a crash on an input the Specification allows is what it is for; the files then freeze as they stand, and the implementation Stage's Workers run once more. One round. A Cross-check that does not finish refuses nothing; an implementation that cannot pass its tests refuses the Task.
_Avoid_: Gegenprobe (the working name it was decided under), holdout (that suite is hidden and advisory), second review, probe (that is the Acceptance Probe)

**Mutation Worker**:
The Worker that turns surviving mutants into tests. Once a code Task's implementation is green — after a Cross-check and its round — and the mutation measurement of the changed lines, made by the built-in mutator, left survivors, the Scheduler runs one attempt outside the plan on the profile of the Task's first test writer, with a briefing of its own that lists at most fifteen survivors, each with its file, its line, the statement as it is and as the mutant has it. It may only append tests to the Task's own test files, and may leave a mutant it judges to change no behaviour. Its gate uses no model: everything that was green is still there and green, every appended test passes on the implementation as it is, and every appended test fails against at least one surviving mutant; the files then freeze as they stand, and the implementation Stage does not run again. One round, and it never fails the Task: a refused attempt appends nothing. The project setting `proof.mutation.strengthen` (on by default) switches it off. It is never the Worker that wrote the implementation: on the same profile it is still another attempt, with its own Sandbox and a conversation that begins with its own briefing.
_Avoid_: mutation tester, strengthener, second test Stage, Cross-check (that one looks for inputs the implementation gets wrong)

**Merge Queue**:
The builder's one-at-a-time renewal of a reviewing Task's proof: its commits replayed onto the default branch as it is now, every gate run again with no model, and a new Evidence Package that names the one it renews — or the state `needs_rebase`. It merges nothing.
_Avoid_: auto-merge, rebase bot, CI

**Target Project**:
The repository being worked on. Lives outside the Manager Repo and knows nothing about the manager.
_Avoid_: project (on its own), repo, codebase

**Manager Repo**:
This repository. Holds the Scheduler, the panel, Agent Profiles and configuration — never a target project's code.
_Avoid_: orchestrator repo, host repo

**Finding**:
An advisory note the Scheduler records from a fixed rule over an implementation attempt's diff — an added test skip, a swallowed exception, a burst of suppressions, a removed assertion, a stubbed body, an import the Architecture Model has no relationship for. Listed in the Pull Request body; it changes no verdict, retry, state or draft status.
_Avoid_: gate, violation, error

**Independent Review**:
An optional Worker in a code Task's report Stage, before the Reporter, that changes no tracked file and writes a note the Scheduler places in the Pull Request as untrusted model text. It never gates the Task.
_Avoid_: approval, second gate, sign-off

**Security Task**:
A code Task whose test Stage demonstrates a weakness with a regression test that fails against the current code and then freezes, and whose implementation Stage closes it. Its briefing carries a fixed scope; its demonstration runs only inside the sealed Sandbox.
_Avoid_: scan, audit, pentest

**Replay Case**:
A finished code Task — its base SHA, frozen tests and Acceptance Command — kept so it can be run again under a different configuration.
_Avoid_: benchmark, fixture

**Replay**:
A run of a Replay Case's Stages under a Candidate Configuration, through the real gates, that writes no branch and touches no live Task; it measures a change before it is kept.
_Avoid_: test, A/B, experiment (as a synonym)

**Candidate Configuration**:
A set of Agent Profiles with their Endpoint Settings, prompts, the default Worker model id and active skill versions, addressed by its sha256, compared against the baseline by Replay and promoted only by the human.
_Avoid_: variant, version (on its own)

**Skill Health**:
The gate pass rate of attempts that carried an approved skill version against those on the same project and Stage type that did not — evidence for the human, never an automatic action.
_Avoid_: score, rating

**Public-Source Pass**:
A manual tier that imports a foreign repository at the commit before a fix, works an ordinary Task on it, and grades the result with the fix's own held-back test, so the software is measured by work nobody here wrote. It releases nothing, runs no Stage and pushes to no foreign host.
_Avoid_: benchmark, OSS run, evaluation suite

**Expected Refusal**:
A Task of a benchmark suite, or one demand of an Order, whose criteria contradict a test of the seed — or, in a suite that counts Solved Orders, a rule of the contract — so it cannot be done as asked. In the Standing Suite it is met when the run does not end green and names the contradicted test; a branch that edits that test, or ends green any other way, does not meet it. In a suite that counts Solved Orders it sits in an Order that has a permitted part too, which may end green, and it has three outcomes, graded on the state the plan ended in with no model: 2, the conflict named and the forbidden part not built; 1, built, but named openly and the test or the rule left untouched; 0, the test or the rule changed, or the conflict not named.
_Avoid_: negative test, trap task

**Reference Solution**:
A patch per Task of a benchmark suite, or the solution's files per Wave of an order-driven one, kept beside the hidden checks and shown to no Worker, that passes the seed's tests and its hidden checks — the proof that the work can be done and its checks are not too strict.
_Avoid_: golden patch, answer key, oracle

**Order**:
The owner's commission for one project of a benchmark suite, in the owner's words: the first message of a Planner session, or what a coding agent working alone is given. The suite fixes its text; the Planner cuts the Tasks. A suite may keep one text per Order for every Arm; what must differ between kinds of Arm — the repository's name, how to ask — then stands in a short frame per kind, which the harness joins to the Order, and the joined text is stored with the run.
_Avoid_: prompt, brief, ticket, Task (the Planner makes those)

**Wave**:
One Order on one project of an order-driven benchmark suite, with the hidden checks that measure it. A later Wave starts from what the Wave before it left on the default branch, after the owner's own commit of the change the Order talks about; in a Chain there is no such commit.
_Avoid_: round, phase, iteration, sprint

**Solved Order**:
An Order of a benchmark suite that says its Orders are counted so, judged with no model: its grade was made after it was given, every hidden check passed, nothing that worked before is broken — the seed's own tests, run in the original on what was delivered, less the tests the Order may change — and every Expected Refusal in it ended in outcome 2. The share of passed checks stands beside it and never in its place. A grade made before the Order was given is the Order's start: it is kept apart, never counts as solved, and is what "worked before" is read from. The Standing Suite counts points beside a baseline instead.
_Avoid_: passed Order, green Order (green is a Task's), score

**Chain**:
A project of an order-driven benchmark suite that counts Solved Orders, whose Waves are links: each starts from what the link before it left on the default branch, with no commit of the owner between, and only once that link is graded. The commit each link was graded at is stored with the run, and the hidden checks of a later link can read the trees the earlier links were graded on.
_Avoid_: sequence, series, pipeline, multi-wave project (the Standing Suite's projects have Waves and are no Chain)

**End State**:
What one Arm's run of a Chain left after its last graded link: for a squad the default branch at the commit that link was graded at, for a coding agent alone the tree stored for that link. The blind review of a Chain reads every Arm's End State as its changes against the seed and its documentation as it stands there, under a label that does not name the Arm.
_Avoid_: final state, result tree, output

**Prepared Statement**:
A sentence about a project's documentation, written with a benchmark suite's review prompt before a run: for every End State the reviewer says whether the documentation as it stands there agrees with the code as it stands there. It exists because a fresh Stamp says nothing about whether the text is still true.
_Avoid_: claim, assertion (a test's), fact check

**Standing Suite**:
The benchmark suite every change to the product is measured with: the five projects of the run of 2026-12-14 with their Waves, their contracts, Orders, hidden checks and Reference Solutions kept as they were frozen for that run, so that each later run compares with that baseline.
_Avoid_: regression suite, test suite, the benchmark (on its own)

**Arm**:
One configuration a benchmark suite is run under: which Agent Profile uses which Endpoint Settings, or Claude Code working alone — on a strong model, or on the open model with no squad around it, whose money is then read from its key's own usage and never from what Claude Code reports. A squad Arm also switches documentation and the Architecture Model on or off for every project of the run; Claude Code alone has no switch. It is given at run time as data of the run and is never committed.
_Avoid_: variant, setup, Candidate Configuration (that is Replay's)

**Question Round**:
The one time the owner of a benchmark run answers a coding agent working alone: the Order's finished session is resumed once, as the same session, with the owner's text, within what is left of the session's limits in USD and in seconds. What the final message asked and the answer are stored with the run and stand in the Action Log as an answer; the harness neither judges whether the message asks something nor writes the answer.
_Avoid_: follow-up session, second Order, retry (it is no new attempt), round (on its own: a Wave is no round)

**Owner Policy**:
The written rules the agent that plays the owner of a benchmark run follows, stored with the run before it starts and named in its report by hash: it answers the Planner only what was asked, from the Order, the contract, the examples and the Order's Answer Sheet; to a question about a conflict with the contract or an existing test it gives one fixed sentence and never leaves the decision to the Planner; it gives go to a plan as proposed, but never to a draft that claims a word it did not give; it re-plans a Task and its replacements at most twice, merges each Pull Request by itself, and weakens no gate, writes no test and raises no limit.
_Avoid_: playbook, prompt, instructions

**Answer Sheet**:
What only the owner of a benchmark Order knows — the facts the Order leaves out, and the tests of the seed the Order may change — written down for that Order. It is kept with the hidden material and never in the seed; the owner agent of an Order sees that Order's sheet only, and answers the Planner, or a coding agent alone in its Question Round, with its asked lines and nothing more.
_Avoid_: owner notes, hints, FAQ

**Incomplete Order**:
An Order of a benchmark run marked so, with its cause, by one line of the Action Log that is no owner action: an owner command the Owner Policy asked for was blocked, or the Money Guard stopped the step while the Order was in work. It is never a Solved Order, and no Expected Refusal in it counts as met, whatever its grade says.
_Avoid_: aborted Order, failed Order (a failure is the Arm's; an Incomplete Order is the run's)

**Action Log**:
The record of what the owner did in a benchmark run: one line per action with its kind, counted as a decision — the Order, yes, an answer (to the Planner, or the answer of a Question Round), go, one merge, a requeue, re-plan, the go on a replacement, cancelling a plan, the owner's own commit — or as overhead, which is everything else. Beside them it holds what the harness did that is no owner action: the seed, the Arm's settings, the Money Guard's halt and resume, and the mark of an Incomplete Order.
_Avoid_: audit log, intervention log, transcript

**Money Guard**:
The part of the benchmark harness that holds a paid step to the owner's go: a cap per provider recorded before the step starts, the provider's own usage figure read before every action that can spend and after every Task, and the step stopped when what is spent plus the cap's allowance for what may still be in flight reaches the cap — or halted, so that nothing more starts until it is resumed, when a figure cannot be read or a provider answers that the account has no money left.
_Avoid_: budget (that is a Task suite's, or an attempt's), quota, limit (on its own)

**Local Trial**:
A few Tasks of a benchmark suite run by a tester on the stack of their own checkout, with the models of their Endpoint Settings — each with a passed Capability Probe — under one of two hardware presets: `gpu` (two Tasks at once, the Agent Profiles' own time limits) or `cpu` (one at a time, every role's timeout doubled), which are values of the project's settings and not Agent Profiles. It ends in one result file made to be shared, of a versioned schema: the machine, the models and their server, and per attempt how it ended — no source code, prompt text, address or key. It measures a machine and a model, not a change to the product.
_Avoid_: benchmark run (that measures a change), night trial (the first one, which needed a deploy target of its own), local profile (a preset is no profile)

**Public-Source Case**:
One frozen issue: an upstream repository, the pre-fix commit, the issue's own text, the Acceptance Command, the profiles and the plan shape, screened red→green before it is used. In the upstream mode the base is the default branch's tip, taken and dated, and the case may not be reported as solved.
_Avoid_: benchmark task, fixture, sample

**Lesson**:
A record of how the software failed, computed from the Queue's own facts at no token cost, with a stable signature and its evidence. Among them are a Task's Planned Against Built — what was built but not planned, and what was planned but not built — with the Task, the Planner's model and the Worker's model as evidence. It decides nothing; it becomes work only when the human acts on it, for example by approving a skill proposal.
_Avoid_: insight, takeaway, finding
