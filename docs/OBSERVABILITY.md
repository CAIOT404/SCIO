# Observability: how to watch SCIO

SCIO can be watched in three layers. Each answers a different question, and none of them needs another:

| Layer | Use it for |
|---|---|
| 1. GitHub | the product's history as a team sees it: milestones, issues, PRs, CI |
| 2. A trace viewer | each model call: latency, tokens, model, cost |
| 3. The dashboard | SCIO's own state machine: which step each thread is on, what stop waits for you, cost by role and feature |

The CLI views (`scio status`, `scio report`) cover the same ground as the dashboard, one command at a time. They are described in section 4. Section 5 covers the events file and the workflow numbers `scripts/metrics.py` computes from it.

On this machine, run SCIO as `uv run python -m scio ...`, never through the `scio` launcher. Windows Application Control blocks the venv's `scio.exe` (CLAUDE.md, I-075). Behind the corporate proxy, set `UV_SYSTEM_CERTS=1` for every `uv` command.

## 1. GitHub

Use it for the record of a product build, and for anything you would show someone else.

With `--gh owner/name`, `scio new` creates the repository, and `scio build` keeps it current. For each milestone it creates a GitHub milestone and an issue per feature. It opens the milestone PR and waits for CI and for your merge. A release goes through a release PR, then a tag and a GitHub Release (ADR 0016).

```sh
uv run python -m scio new --prompt "<idea>" --dir ../myproduct --gh owner/myproduct
uv run python -m scio build --product ../myproduct --gh owner/myproduct
```

GitHub shows what SCIO published. It does not show the step a thread is on, a stop that has not reached a PR yet, or what a feature cost.

## 2. A trace viewer for model calls

Use it for one model call at a time: how long it took, which model served it, its tokens and its cost, and where retries happened.

SCIO emits OpenTelemetry GenAI spans from the harness ([`scio/harness/telemetry.py`](../scio/harness/telemetry.py)), so this layer needs no SCIO code. Any viewer that accepts OTLP over HTTP works.

### Turn it on

1. Install the `otlp` extra. `uv sync` installs exactly the extras you name and uninstalls the others, so never run a bare `uv sync --extra otlp` (guardrail 21, I-124). Sync every extra, or add `--extra otlp` to the extras you already sync:
   ```sh
   UV_SYSTEM_CERTS=1 uv sync --all-extras
   ```
2. Set the exporter and the endpoint, then run SCIO as usual:
   ```sh
   export SCIO_OTEL_EXPORTER=otlp
   export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
   uv run python -m scio build --product ../myproduct
   ```
   - `SCIO_OTEL_EXPORTER` takes `none` (the default), `console` (spans printed to stdout) or `otlp`.
   - The exporter sends OTLP over HTTP, as protobuf. `OTEL_EXPORTER_OTLP_ENDPOINT` is the collector's base URL, without a path; the exporter appends `/v1/traces` itself. Do not put `/v1/traces` in this variable, or the path is doubled. To give the full URL instead, set the standard `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (for example `http://localhost:4318/v1/traces`).
   - Unset, the endpoint is `http://localhost:4318/v1/traces`, the standard OTLP HTTP port.
   - Spans are batched and flushed when the process exits.

### Arize Phoenix

Phoenix takes OTLP over HTTP on its UI port, 6006, not on 4318:

```sh
docker run --rm -p 6006:6006 arizephoenix/phoenix:latest
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006
```

Open http://localhost:6006. Without Docker, `pip install arize-phoenix` and `phoenix serve` start the same server.

### Jaeger all-in-one

Jaeger takes OTLP over HTTP on 4318 and serves its UI on 16686:

```sh
docker run --rm -p 16686:16686 -p 4318:4318 jaegertracing/all-in-one:latest
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
```

Open http://localhost:16686 and pick the service `scio`.

### What the spans carry

Attribute names follow the OTel GenAI semantic conventions at the version pinned in `telemetry.SEMCONV_VERSION` (1.37.0). The service name is `scio`.

- **`invoke_agent <role>`**, one per model call:
  - `gen_ai.operation.name` (`invoke_agent`), `gen_ai.agent.name` (the role), `gen_ai.provider.name`;
  - `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.response.id`, `gen_ai.response.finish_reasons`;
  - `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens`;
  - `scio.usd` (the call's cost at SCIO's prices) and `scio.attempts` (retries included);
  - `scio.tag.<key>` for each tag the node set: `scio.tag.thread` (the thread id) on every node's calls, plus keys such as `step`, `attempt`, `round`, `debug`, `explore`, `trigger`, `plan_version`, `milestone` or `revision` where they apply.
  - `scio.thread_id`, the thread id again, on every call that carries the `thread` tag.
  - A failed call has status `ERROR` and the exception recorded.
- **`execute_tool <tool>`**, one per tool a worker ran through SCIO's toolbox: `gen_ai.operation.name` (`execute_tool`), `gen_ai.tool.name`, `scio.call_index` and `scio.role`.

Each model call is its own trace; there is no span for a node or a whole thread. To follow one thread, filter on `scio.thread_id`.

Prompt and completion text is off by default. `SCIO_OTEL_CAPTURE_CONTENT=1` adds `gen_ai.system_instructions`, `gen_ai.input.messages` and `gen_ai.output.messages`. These hold the prompts and the code the model saw, so turn it on only for a viewer you trust.

### Under the Claude Code worker backend

With `SCIO_WORKER_BACKEND=claude_code` (ADR 0012), a worker turn (coder, debugger, documenter, explorer) runs inside the `claude` binary, outside the harness's call path. SCIO records its cost in the ledger, then emits one `invoke_agent <role>` span for it (I-122). A resumed summary call is a turn of its own and gets its own span. The span is written when the turn ends, so it starts the turn's own API time (from `duration_api_ms`, I-210) before that and carries the attributes above: `gen_ai.response.id` is the Claude Code session id, `scio.attempts` is 1, and there is no `gen_ai.response.finish_reasons`, which the binary does not report. The tools run inside the binary, so they produce no `execute_tool` spans. The tool-less roles (`SCIO_PROVIDER_OVERRIDE=claude_code`) go through the harness as before.

## 3. The dashboard

Use it to watch a build live: every thread in one place, the step each one is on, the stop that waits for you, and where the money goes. The design and its limits are in [ADR 0017](adr/0017-dashboard.md).

### Run it

```sh
UV_SYSTEM_CERTS=1 uv sync --all-extras    # the dashboard extra, the others kept (guardrail 21)
uv run python -m scio dashboard --root . --root ../graphcalc-run
```

Open http://127.0.0.1:8765. `--port` changes the port.

A root is a directory SCIO ran in: the directory a `scio run`, `scio new` or `scio build` was started from. It holds `.scio/checkpoints.sqlite` (the checkpoint DB) and `.scio/ledger/` (one cost ledger per thread). Name one `--root` per directory; the example shows SCIO's own threads and the graphcalc run side by side. A root without a checkpoint DB is listed with no threads. A root whose DB cannot be read is left out of the threads list and logged, and the other roots still show.

### What it shows

- **The threads list**, grouped by root and product. Each row has its kind (build, bootstrap or task), phase, exit reason, last update and cost, and a status:
  - a **waiting** badge, carrying the stop's question, when a thread waits for your decision. Once you answer and the node runs again, the thread reads in progress;
  - a **crashed** badge when the process died in a node: the latest checkpoint has a pending error. A resume clears it only when the resumed node returns, so a resumed build can read crashed for a whole feature attempt (I-133);
  - a **stopped** badge, with its reason, when the recovery supervisor ran the build and its process is gone. The check is PID plus creation time, so a reused PID never counts as alive. The badge also shows when the supervisor recorded the run as orphaned, killed as hung, or exited non-zero (#102). A build run without the supervisor still has no liveness signal: if it is killed without an exception, it reads in progress, and its last update shows how long it has been quiet.
- **Open questions** (ADR 0020): each parked feature's design question, with its attempt, age and issue link, and an answer box. Send posts your answer on the feature's issue when the build has a GitHub repository, and saves it in the workspace's answer file either way. If the post fails or takes over 30 s, the answer is still saved and the page says why the post failed. The build reads the answer on its next pass. The count shows beside the status badges.
- **The recovery supervisor**, when it runs your builds. The dashboard reads its `state.sqlite` read-only, through `SCIO_RECOVERY_HOME` or `%LOCALAPPDATA%/SCIO/recovery`. It lists the escalated incidents from the last 14 days first, as "needs you" with their reason, then the open ones. Each is linked to the build thread it interrupted, with its latest events. Closed incidents are not shown. `GET /api/recovery` serves the same view.
- **A build thread:** the milestone and its features, with each attempt's tier, status, iterations, escalations, cost and commit, and a link to the feature's own thread. The attempt running now is listed too, as `running`: SCIO records an attempt in the build's state only when it ends. Also the integration check lines and the PR link.
- **A feature thread** (a task): iterations, escalations, and the last test and verify lines.
- **A bootstrap thread** (`scio new`): the interview's questions, each revision round's notes, the bootstrap commit and the repository.
- **The lit graph:** the thread's graph (build, bootstrap, or the task's tier) drawn from the same source as ARCHITECTURE.md's diagrams, with the nodes it runs next lit. Mermaid loads from a CDN; without it the page falls back to text.
- **Costs** by role and, for a build, by feature over every attempt. A build's total includes its feature threads and is the figure `scio report` prints, built by the same functions. While a feature runs, its spend so far (its cost ledger, updated with every model call) is in the breakdowns and shown on its own as the running spend, but not in the total until the attempt ends.
- **The live timeline:** the thread's ledger of facts, guesses and decisions, oldest first.

The page updates without a reload. While a page is open, the server checks each thread once a second for a new checkpoint, a new pending write (a stop or a crash) and ledger growth, and pushes the threads that changed over a WebSocket. Nothing polls with no page open.

### Safe beside a live build

The dashboard is read-only except for one write: your answer to a parked feature's question (`POST /api/answer`, protected by a token made at each launch). It posts an `answer:` comment on the feature's issue when the build has a GitHub repository, and writes the workspace's answer file (`.scio/answers/<question_id>.md`). It never writes a checkpoint (ADR 0020). It opens the checkpoint DB read-only and closes each connection after each read, so it never holds up the build's writes. It is safe to run beside a live build. On an idle DB it may leave empty `-wal` and `-shm` files next to it; they are SQLite's index files, and the next writer cleans them up. The DB file itself is not changed.

The dashboard answers only on 127.0.0.1. It refuses a request whose `Host` is not 127.0.0.1 or localhost, and a live-update connection or an answer from any page but its own. No other page can frame it. It answers a parked feature's design question, but not a stop: answer a stop from the CLI (`scio build --product DIR --decision "<text>"`, or `scio new --thread ID --decision "<text>"`).

## 4. The CLI views

These read the same files, one command at a time:

```sh
uv run python -m scio status --product ../myproduct     # the product's milestones and features
uv run python -m scio report --thread build-myproduct-m1 # one thread's report
```

- `scio status --product DIR` prints the product's `.scio/product/progress.json`: the bootstrap commit and build thread, each milestone with its features, PR and cost, and each feature's status, tier and commit.
- `scio report --thread ID` writes one thread's report (a task, a build or a bootstrap) to `--out` (default `.scio/reports`): tokens and cost by role, escalations, the timeline and tool signals.
  - It reads the checkpoint DB of the current directory (`SCIO_CHECKPOINT_DSN`, default `sqlite:///.scio/checkpoints.sqlite`). Run it from the root the thread ran in, or point `SCIO_CHECKPOINT_DSN` at that root's DB.

## 5. The events file and the workflow numbers

Use these to measure a build's workflow: how often verify fails, how long a build waits for you at each kind of stop, how often batched features conflict, and how long a thread waits between model calls (issue #191). `scio build` and `scio new` record the events, and `scripts/metrics.py` turns them into numbers.

### The events file

The file is `.scio/events.jsonl` in the directory SCIO ran in, beside the checkpoint DB and `.scio/ledger/`. It holds one JSON object per line, and each line has `at` (UTC), `kind` and `thread`:

| `kind` | Written by | Fields |
|---|---|---|
| `verify` | the verify node of each feature run (task mode writes none) | `feature_ids`, `ok`, `failure_kind`, `seconds`, `suite_runs` (its `run_tests` calls), `iteration` |
| `stop` | `scio build` and `scio new`, when they return paused | `stop_kind`, `node`, `feature` (set only at a feature's decision), `reason` (the first 300 characters of the question) |
| `resume` | `scio build` and `scio new`, when they resume a paused thread | `decision` (its first 120 characters; null for a rerun without `--decision`) |
| `batch_merge` | the merge of a batched feature onto the milestone branch (ADR 0018) | `milestone`, `feature`, `attempt`, `ok`, `conflict_files` (empty when it merged), `how` |

The stop kinds:
- for `scio build`: `feature_decision`, `questions_wait`, `gate_decision`, `merge_wait`, `release_decision`, `release_merge_wait`;
- for `scio new`: `answers`, `approval`, `publish`.

How the events are written:
- Stops and resumes are written by the command, never inside the node that asks. On resume, LangGraph runs a node's code before `interrupt()` again, so an event written in the node would be written twice.
- A rerun of `scio build` without `--decision` on a waiting thread also writes a `resume`. At `questions_wait` the rerun reads the answers and goes on. At any other stop it asks again and writes a new `stop`.
- The file is append-only and not tracked. In the layout `scio.sh` runs, the workspace's `.scio` sits beside the product, outside the product's repository.
- If a write fails, SCIO logs it once and the build goes on. A reader skips a torn last line.

Each cost-ledger line also carries `started_at`: its call's end (`at`) minus its `latency_ms`. Lines written before this change have none.

### The numbers

```sh
uv run python scripts/metrics.py --product-root ../budgettracker-run
```

With `--product-root`, the `graphcalc` line, and the `graphcalc` object of `--json`, add:

- **verify failed:** the verify events in the window that were not ok, over all of them, with the failure kinds.
- **handoff:** the median and p90 seconds between the end of one model call and the start of the next in the same thread, from the cost ledgers. Lines without `started_at` are skipped and counted. Two caveats:
  - on the claude_code backend, `latency_ms` is the session's API time only, so `started_at` falls late in the session;
  - a gap across a human stop or a feature's run counts too, so the p90 reads high.
- **stopped:** the hours at each kind of stop. Each stop runs to its thread's next resume, or to now while there is none (`now:` names those kinds). A stop asked again before a resume counts as the same stop.
- **batch conflicts:** the batch merges with conflicting files, over all batch merges.

A workspace with no events file reads "not recorded: events", never zero.

## See also

- [ADR 0017](adr/0017-dashboard.md): the dashboard's decisions and their reasons.
- [ARCHITECTURE.md](ARCHITECTURE.md): the graphs the dashboard draws, and the one-writer rule it keeps.
- [`scio/harness/telemetry.py`](../scio/harness/telemetry.py): the span names and attributes.
- [`scio/dashboard/contract.py`](../scio/dashboard/contract.py): the dashboard's API and its JSON shapes.
