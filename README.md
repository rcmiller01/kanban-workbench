# Kanban Workbench

Kanban Workbench is a standalone fork of the Hermes Kanban dashboard plugin. It keeps the Hermes board, drag-and-drop UI and dispatcher, and adds independent plan and patch review, public acceptance checks, budget previews, usage metering, and orchestrator notices for cards that need attention. Review targets can be local Git repositories, GitHub pull requests or Forgejo pull requests.

> **Attribution.** This is a fork of the Kanban dashboard plugin from [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent), released under the MIT license. Copyright (c) 2025 Nous Research. The upstream plugin is [`plugins/kanban`](https://github.com/NousResearch/hermes-agent/tree/4ca1d3b7596d75d325c14b031b00f17092dfce23/plugins/kanban) and its documentation is [`kanban.md`](https://github.com/NousResearch/hermes-agent/blob/4ca1d3b7596d75d325c14b031b00f17092dfce23/website/docs/user-guide/features/kanban.md), both at commit `4ca1d3b7596d75d325c14b031b00f17092dfce23`, the commit this repository's CI pins and the one every comparison below was made against. The structure and much of the wording in the overview sections below follow that upstream page. The plugin keeps the [upstream MIT license](kanban-workbench/LICENSE).

Not affiliated with or endorsed by Nous Research. Problems in Hermes itself belong with Nous Research; see [SECURITY.md](SECURITY.md).

## What's different from upstream

Every line below was checked against a diff of this repository's plugin with upstream `plugins/kanban` at the commit above. The dashboard stylesheet (`dist/style.css`) is byte-for-byte identical to upstream. No upstream API route was removed. Each line says what you would notice.

### Packaging and identity

- It installs as its own plugin, `kanban-workbench`, with its own tab (`/kanban-workbench`) and API prefix (`/api/plugins/kanban-workbench/`), so it can sit next to the stock Kanban tab. Version 0.4.2.
- It adds a plugin manifest (`plugin.yaml`) that hooks four Hermes events: `kanban_task_blocked`, `on_kanban_dispatch_tick`, `pre_tool_call` and `pre_llm_call`. Upstream's plugin directory has no such manifest.
- It adds a separate Desktop page ("Kanban Workbench" in the sidebar) with the budget, queue, usage and repository-evidence panels.
- It adds an offline viewer (`offline.html`) that opens a board snapshot JSON file without a server.
- It does not ship upstream's `systemd/hermes-kanban-dispatcher.service` or the upstream documentation. The dispatcher stays Hermes' own.

### Plan review before implementation

- A new launch option, **Create a plan for independent review**, makes a plan card for a planner profile and a different reviewer profile instead of a normal worker card.
- Workers get a new tool, `kanban_workbench_review`, with six actions: `create_plan`, `submit_plan`, `approve_plan`, `handoff`, `compare` and `pass`.
- The reviewer approves a numbered plan revision with proof, or sends it back with `kanban_request_changes`, and each submission shows the earlier finding.
- Approved plan text is given to linked implementation cards when their workers start.
- Reopening an approved plan clears its approval and returns it to its planner, so a new submission and approval are needed again.
- A card's plan history can be read from the API (`GET /workbench/plans/{id}`).

### Repository delivery and review

- Cards can be bound to a registered local Git repository, a Forgejo repository or a GitHub repository; the launcher gets a "Use repository worktree template" option that needs a workspace, branch, description and fix key.
- A handoff records the exact head and base commit under review, and a passing review needs the assigned reviewer, a matching head and pasted verification output.
- A card with repository evidence cannot be completed until that evidence verifies, and the dashboard fills in the verified proof as the result if you give none.
- Repository evidence is read-only: Workbench never writes to a forge, and its Forgejo reader uses GET only, follows no redirects and sends its token only over HTTPS.
- A second review shows the previous finding, whether the commit changed, the new base, changed checks and the diff, and the reviewer's first turn gets up to 4,000 characters of that diff.
- Reviewers get written review guidance at the start of a review turn.
- A board can **Require review on all cards**, including existing unfinished ones; `upgrade-reviews` applies the database guard to an older board.
- Repositories can declare public acceptance checks that run in a locally installed, digest-pinned Docker image with no network, a read-only root and memory, CPU and process limits.
- A card can require planner-written public test cases, and the checks are frozen when the card is created and rerun at completion.
- Creating a repository card is refused when the same fix key or branch already has active work on the board, when another card owns that checkout, when the branch is `main` or `master`, or when an open GitHub or Forgejo PR already covers the fix.
- Workers on enrolled delivery cards are blocked from merging pull requests and from pushing anywhere but their assigned branch.

### Budget, usage and cost control

- Launching a card for the orchestrator, planner, reviewer or `qwen-worker-1`/`qwen-worker-2` profile now needs a budget preview first; the dashboard shows the forecast and asks you to confirm, and the API answers 409 without one.
- A preview forecasts OpenRouter credit use or Codex and Anthropic subscription windows for the primary route and any fallback, with an optional deadline and "start after reset" time.
- A fallback route can be picked for a new or existing frontier card, but only from a priced, unexpired, unused preview.
- Forecasts start from a bundled reference set (`reference-costs.json`, 20 reference per-item observations) and switch to your own completed jobs after three eligible ones.
- Teams that share an account can describe it in `allowance-pools.json` so previews account for other open jobs.
- Every worker model request is recorded in a local call ledger with tokens, cached tokens, known OpenRouter dollars, timing and time to first token, and a usage panel and `GET /workbench/usage` read it.
- An optional `call-policy.json` reserves a per-board token pool (with a reviewer reserve) and limits concurrent requests per local model endpoint.
- A new card with an explicit retry limit below two gets two, and **Raise retry limits below two** lifts explicit limits of zero or one on open and future cards.

### Attention, timing and cleanup

- Cards in Ready show how long they have been Ready ("Ready 5m ago", with the exact time on hover) instead of how long ago they were created.
- A card stuck in Ready past a timeout, or blocked in an actionable way, queues a notice card for the orchestrator profile.
- The timeout (`kanban.diagnostics.stranded_threshold_seconds`, default 1800) is editable under **Orchestration settings**, and the settings API reads and writes it.
- An open tab checks for stalled cards on load and every 30 seconds, so notices are queued even if the gateway is offline.
- Blocking a card now needs a reason, through the dashboard prompt, bulk actions and the API.
- A blocked card can be marked **Superseded** by a replacement card; its dependencies move to the replacement and it shows "Superseded by ...".
- Cards can be scheduled for release at a given time, keeping their unfinished dependency gates.
- The board can write a read-only JSON snapshot (card IDs, titles, assignees, statuses, timestamps) to a configured private path, refreshed on each maintenance pass.

### Dispatcher and notification behaviour

- A worker that exits with code 130 is recorded as `interrupted` and returns to its lane without adding to its failure count.
- The "active PR" respawn hold now lifts once every GitHub PR linked in recent comments is merged or closed, and stays on (fail-closed) when a PR is open, unreadable or times out.
- Repeated crashes of the same card and exit type collapse into one notification ("N consecutive crashes"), and repeat pings are suppressed for five minutes.
- Maintenance (attention checks, board upgrades, due releases, snapshots and cost collection) runs on dispatcher ticks, at most once every 25 seconds per board.
- Editing a card (title, description, priority, model, assignee, status) is applied in one transaction, replacing upstream's separate steps.
- Board refreshes ask the server only for cards changed since the last event (`GET /board?since=`), with a full reload every 60 seconds and whenever the change set is large or involves link changes.

### API and endpoints

- 15 new routes under `/api/plugins/kanban-workbench/`: `GET /workbench/overview`, `/usage`, `/repositories`, `/repositories/{name}`, `/evidence/{id}`, `/changes/{id}`, `/plans/{id}`; `POST /workbench/preview`, `/routes/{id}`, `/handoffs/{id}`, `/proof/{id}`, `/schedule/{id}`, `/policy/{policy}`, `/delivery-workers`, `/attention/check`.
- `GET /board` takes `since` and returns an `order` manifest for incremental refreshes.
- `GET /tasks/{id}` and board cards add `ready_since`, and archived replaced cards add `superseded_by`.
- `POST /tasks` accepts `template`, `fix_key`, `repository_target`, `review_group`, `plan_reviewer`, `branch_name`, `max_retries`, `completion_contract` and the budget quote, route and wait fields.
- `PATCH /tasks/{id}` accepts `superseded_by`, which must be sent alone; `POST /tasks/bulk` accepts `block_reason`.
- `GET` and `PUT /orchestration` add `stranded_threshold_seconds`.

### Command line

- `kanban-workbench/cli.py` adds `schedule`, `supersede`, `snapshot`, `maintain`, `upgrade-reviews`, `require-reviews` and `enable-retry-floor`.
- `kanban-workbench/kanban.py` runs the stock `hermes kanban` command with the Workbench review, dispatch and respawn adapters loaded, so CLI completions pass the same checks.

### Dashboard

- A collapsible **Budget, queues and repository evidence** panel on the board holds the launcher, route picker, usage and review history, and repository evidence tools.
- The launcher adds a budget confirmation dialog for the profiles listed above, a **Superseded** button on blocked cards, and a **Ready timeout (seconds)** field.
- The rest of the board (columns, drag and drop, drawer, filters, live updates, theme) is the upstream UI.

### Tests and CI

- It ships four test files at the repository root: `test_fork.py`, `test_audit.py`, `test_attention.py` and `test_dev_respawn.py`. Upstream's plugin directory ships no tests of its own.
- It adds a GitHub Actions workflow that downloads Hermes at the pinned commit, builds an isolated Hermes environment (Python 3.14) and runs all four test files plus a Node syntax check of the two JavaScript entry points. It runs on pushes to `main` and by hand, with read-only permissions.

## What the plugin gives you

The upstream Kanban plugin shows one column per status (`triage`, `todo`, `ready`, `running`, `blocked`, `done`, plus `archived` on request), with cards that show their ID, title, priority, tenant, assignee, comment and link counts, and a progress pill when they have dependents. Live updates arrive over a WebSocket that tails the append-only `task_events` table, drag and drop changes status through the same `kanban_db` code the CLI uses, and a side drawer edits titles, assignees, priorities, descriptions and dependencies. All of that is unchanged here.

Workbench adds the review, budget and attention features listed above; **Package layout** below shows where each piece lives.

## Architecture

As upstream, the GUI is a read-through-the-DB and write-through-`kanban_db` layer. Workbench keeps that shape and places its additions beside it:

```text
React SPA (dist/index.js)          Desktop page (desktop/plugin.js)
        |  REST + WebSocket (task_events tail)        |
        v                                             v
FastAPI router  dashboard/plugin_api.py  (/api/plugins/kanban-workbench/)
        |  stock routes + /workbench/* routes
        v
kanban-workbench/*.py  (reviews, plans, forges, budget, calls, attention, operations, ...)
        |  adapters installed into Hermes' dispatcher, notifier and tool hooks
        v
~/.hermes/kanban.db (board, WAL)      plugin-data/kanban-workbench/ (forecasts, call ledger, config)
```

Workbench keeps its own state next to Hermes, never in this repository: forecasts and the call ledger are SQLite files under `plugin-data/kanban-workbench/` in the default Hermes root, and its optional configuration files (`repositories.json`, `call-policy.json`, `allowance-pools.json`, `replicas.json`) live in the same folder.

## Security model

As upstream, plugin routes are not behind the dashboard's authentication; they rely on the dashboard being bound to localhost. Do not expose the dashboard on a shared network. The board holds task bodies, comments and workspace paths. Workbench's review checks are controls inside a trusted board. A typed reviewer name is an attribution, not an authenticated identity, and an administrator with database access can change these controls. Merge and push protection must still be enforced on the forge. See [SECURITY.md](SECURITY.md) to report a problem.

## Installation and guide

The installable plugin is in [kanban-workbench](kanban-workbench/). Its [plugin guide](kanban-workbench/README.md) covers installation, configuration and use of each feature in detail: plan review, repository inventory, worker and CLI paths, budgets, metering, scheduling and notices. Activation is separate from copying the files. No live deployment is part of this repository.

### Package layout

```text
kanban-workbench/            the Python plugin for the Hermes user-plugin directory
  dashboard/                 stock-route and /workbench/* API, plus the dashboard bundle (dist/)
  desktop/plugin.js          the separate Desktop page
  *.py                       review, plan, forge, budget, call, attention and runtime modules
test_*.py                    the verification suite
.github/workflows/ci.yml     the same suite on GitHub
```

## Verification

Run the following commands from this checkout in a Hermes development environment with its test dependencies and Node.js available.

```sh
python -B test_fork.py
python -B test_audit.py
python -B test_attention.py
python -B -m pytest -p no:cacheprovider -q test_dev_respawn.py test_handoff.py test_recovery.py
node --check kanban-workbench/desktop/plugin.js
node --check kanban-workbench/dashboard/dist/index.js
```
