# Running locally, with any model

tommy's squad speaks to models through one client and two wire protocols:
OpenAI Chat Completions, which every provider in `config/providers.yaml`
speaks, and Anthropic's Messages API, which only the optional provider
`anthropic-native` uses. Nothing in the core presupposes a vendor or a large
model. What differs between a hosted model and a small one on this machine is
a value in the catalog or in a profile's Endpoint Settings, never a code path.
This page lists what bound the core to large hosted models, says how to run the
whole stack on one machine with its own model, and says what a small model
cannot do here.

## What bound the core, and what changed

Each row is a finding of the audit made for this page: where it was, what it
assumed, and what was done about it. "Open" rows are proposals, not yet built.

| # | Where | What it assumed | Done |
|---|---|---|---|
| 1 | `agentctl/agent/loop.py` `_caches_prompt` | Only Anthropic's API caches a prompt: the loop asked for that API by name (and imported its adapter) before it left old tool results alone. A local server that reuses its prefix lost it to every stub. | Providers say it themselves: `prefix_cache` (`none`, `automatic`, `cache_prompt`). The loop names no provider, and since 2026-12-16 it does not read `prefix_cache` either: old tool results are aged by one rule for every provider, only when a request's estimate and the answer's room would fill more than 70 % of the endpoint's `context_window`, oldest first, until the estimate alone fills at most 50 % (`AGE_ABOVE_PERCENT`, `AGE_DOWN_TO_PERCENT`; the event `agent.aged`). A result the model has not yet been shown is never stubbed; what then does not fit is refused as too large. An endpoint whose window is not known is never aged. |
| 2 | `agentctl/agent/anthropic_native.py` `MAX_TOKENS = 32000`; the Chat Completions body sent no limit | An answer may be 32k tokens long; a small window has no room for that. | Endpoint Settings `max_output`, sent as `max_tokens` (and as the native adapter's limit). |
| 3 | `agentctl/agent/model.py` `ModelClient(timeout=300)` | Every request answers within five minutes. A model on a CPU reading an 8k prompt does not. | Endpoint Settings `request_timeout`, 10 s to 12 h. The probe waits as long as that, at most 40 s. |
| 4 | `agentctl/profiles.py` `TIMEOUT_SECONDS = (10, 7200)`; setting `roles.*.timeout` | A Worker finishes within two hours. | Both now go to 12 hours. |
| 5 | `agentctl/endpoints.py`: a catalog provider is remote by construction | `vllm`, `llama-cpp` and `ollama` always send off this host, so a local server needed a custom provider to be called local. | A self-hosted catalog provider (no public address) may declare `locality: local`. Undeclared it stays remote. |
| 6 | `config/providers.yaml` | Every server is one of the named makes. | A generic `local` entry: Chat Completions, nothing sent that a server might not take. |
| 7 | `agentctl/agent/loop.py` context check; `context_window` optional | The window is either unknown or checked against the history only, with no room for the answer. | The check counts the answer's room. A first request that does not fit is refused before it is sent, as a configuration error naming the numbers and the remedy. |
| 8 | `agentctl/probe.py` | A reply in prose passes: any answer is a working endpoint. | The probe records capabilities (tool call, served window, speed; migration 0056) and refuses, with a warning, a model that cannot call the tool or whose window cannot hold the profile. |
| 9 | Briefing: repository map (8 KB), Architecture Excerpt (6 KB), skills (up to 32 KB), an uncapped previous report; tool results kept up to 12,000 characters | The window is large. | `briefing: compact`: no map, excerpt or skills; of the previous report only the gate's lines, the first failing assertion and the diff stat of what the attempt changed; capped messages; tool results capped at 3,000 characters (a `run` result keeps its last 2,000 and its first 800, a test run's summary standing last). Old tool results are aged by the rule of every endpoint (row 1): only when the window forces it. Until 2026-12-16 a compact endpoint stubbed every tool result older than two turns from the third turn on, however empty its window was. |
| 10 | Tool-call format: only the OpenAI `tool_calls` field, arguments as JSON | The model emits structured calls. Small models often write the call as text (`<tool_call>{…}</tool_call>`), or as invalid JSON, which ends the request as a malformed reply. | The probe now detects it and refuses such a model per profile. With `--jinja`, llama.cpp's server reads the calls of a model whose chat template supports tools and answers them in the structured field. **Open:** an opt-in text-call parser per provider, and a malformed argument returned to the model as a tool error instead of failing the request. |
| 11 | `prompts/planner.md` and the board's tools | The Planner's model holds about 9,900 tokens before the conversation starts in the default set of tools (below; it was about 14,000 before the prompt was rewritten by case and the tools were split into groups). Each Tool Group the owner switches on for a session, and the architecture tools of a project with the model enabled, add their tools. | Measured; a test holds the default set at 10,000 tokens or less. **Open:** whether a small model plans well with it. |
| 12 | Prompts that only capable models follow | A test Worker writes tests that fail before the implementation exists and name their criterion (`ASSERTION_NOTE`, `CRITERIA_NOTE`). Every Worker works through many tool calls. The reviewer and the holdout Worker judge code. | The Worker prompts are small (300 to 575 tokens). The night trial ([NIGHT.md](NIGHT.md)) ran a 4B model under an ageing rule that has since been removed (row 9): its tool results were stubbed from the third turn with three quarters of the window empty, and its test Worker failed by reading the same thing again. No test attempt passed, so the implementation and report Stages were never reached. What a small model can do in the test Stage is open until it is measured under the present rule. Run `gates.matrix.mode` and `gates.criteria.mode` as `advisory` for a small model, and give a CPU deployment's roles a `timeout` of 1,800–3,600 s. |
| 13 | `docker/worker/Dockerfile.base`: `FROM python:3.12-slim`, `pip install pytest` | A rebuild builds the same toolchain. It does not: the tag moves. | The base is pinned by digest and pytest by version. `sandbox.image_digest` pins a project's Sandbox to one image id. |
| 14 | Overlays install from a package index at build time | A build has internet. | `scripts/wheelhouse.py` downloads an overlay's wheels once into its own context; `example-offline.Dockerfile` installs with `--no-index`. `sandbox.offline` builds with `--network none` and refuses, by the gate `offline`, a run that failed for want of the network. |
| 15 | Model names | None is wired into the code. `config/prices.yaml` names models as a price table, `scripts/bench/` names them in a suite's note, and the catalog's comments name them where a behaviour was verified. | Nothing to change: data, not code. |
| 16 | The `anthropic` SDK | It is in the application image's requirements and imported only inside the native adapter's functions. | Unchanged: a deployment that never names `anthropic-native` never imports it. |

## What a role costs a window

`python3 scripts/briefing_budget.py` measures each role's first request in the
loop's own estimate (characters divided by four, a deliberate over-estimate).
The sample Task is a heavy one: the repository map and the excerpt at their
caps, one skill, a previous report and a message. A real Task costs less.

```
role                   stage            prompt   tools    full  compact
crosscheck             report              527     458    6519     1611
implementer-small      implementation      315     458    6286     1378
reporter               report              516     458    6511     1603
reporter-small         report              516     458    6511     1603
reviewer               report              575     246    6357     1449
testwriter             test                369     458    6627     1719
testwriter-security    test                550     458    6807     1899
testwriter-small       test                369     458    6627     1719
planner                -                  1859    8024    9945     9945
```

Add the answer's room (`max_output`, or 2,048 tokens) and the conversation
that grows with every tool call. A compact Worker therefore starts at about
4,000 tokens: an 8k window is tight, 16k is workable, 32k is comfortable. The
Planner needs at least 32k.

## The stack on one machine

The stack has never contained nginx, certbot, Basic Auth or a subdomain. Those
belong to a server's host. On one machine everything publishes on
`127.0.0.1` as `.env.example` already says: Forgejo on 3000, the panel on
8090, the board on 8091. `compose.local.yml` adds one optional service,
`model`, a llama.cpp server that the builder reaches as `http://model:8080/v1`
and that publishes nothing.

Nothing below has been started by the change that wrote it. These are the
steps for the owner.

1. **`.env`**: copy `.env.example`, fill the passwords, and add:

   ```
   LLAMA_CPP_IMAGE=ghcr.io/ggml-org/llama.cpp:server@sha256:<digest>
   MODEL_DIR=../tommys_squad.deploy/models
   MODEL_FILE=<a GGUF file in MODEL_DIR>
   MODEL_CONTEXT=16384
   MODEL_THREADS=4
   MODEL_CPUS=4
   MODEL_MEMORY=8g
   WORKER_BASE_URL=http://model:8080/v1
   WORKER_MODEL_ID=<the model's name>
   ```

   Pin the image by digest: `docker pull` it once and read `RepoDigests` with
   `docker image inspect`. `MODEL_MEMORY` must hold the model file and its
   KV cache for `MODEL_CONTEXT` tokens.
2. **`providers.env`**: `LOCAL_API_KEY=placeholder`. The server checks no key,
   and the variable must not be empty.
3. **Start**:

   ```
   docker compose -f docker-compose.yml -f compose.local.yml --profile model up -d
   ```

4. **Endpoint Settings**: in the panel, under Endpoints, or as
   `profiles/endpoints/<profile>.yaml` in the deployment folder, one for each
   Worker profile a Task names:

   ```yaml
   provider: llama-cpp        # or `local` for a server of another make
   model: <the model's name>
   base_url: http://model:8080/v1
   api_key_env: LOCAL_API_KEY # the placeholder from providers.env
   locality: local            # nothing leaves this host
   context_window: 16384      # what MODEL_CONTEXT serves
   max_output: 2048
   request_timeout: 1800
   briefing: compact
   ```

   Saving sends the probe. It answers with the capabilities it found, and it
   refuses a model that cannot call tools or whose window cannot hold the
   profile, naming the profile. A local endpoint needs no
   `allow_remote_source`.
5. **The Planner** needs about 10,000 tokens before its first word, with its
   default set of tools; a group the owner switches on for a session adds its
   tools. Keep it on a large model, local or remote, or plan Tasks from outside
   through the board.
6. **A project without internet**: set `sandbox.offline: true` in its project
   file. If it has an overlay, fill the overlay's wheels once with
   `python3 scripts/wheelhouse.py docker/worker/overlays/<project>` and install
   them as `example-offline.Dockerfile` does. Pin the image the Sandboxes run
   with `sandbox.image_digest` once it is built.
7. **Strictness for a small model**: `gates.matrix.mode: advisory` and
   `gates.criteria.mode: advisory` report what a small model gets wrong without
   failing every attempt over it. The sacred gates (paths, frozen, red, green)
   stay as they are.

## What stays open

- A model that writes its tool calls as text is refused, not understood (row
  10).
- The Planner does not fit a small window (row 11).
- Which roles a small model actually manages, the test Stage included. The
  night trial ([NIGHT.md](NIGHT.md)) measured a 4B model under an ageing rule
  that has since been removed, so its result does not answer this (row 12).
