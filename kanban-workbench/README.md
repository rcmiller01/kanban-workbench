# Kanban Workbench

This is a standalone source fork of the MIT-licensed Hermes Kanban dashboard from [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) (Copyright (c) 2025 Nous Research), with its own plugin ID. The [repository README](https://github.com/rcmiller01/kanban-workbench#whats-different-from-upstream) lists everything this fork changes compared with upstream, and the upstream plugin and docs it was compared against are pinned there. The archive contains the Python plugin, a web dashboard, a Desktop page, and a disposable-board verification script. The original dashboard and the underlying Hermes dispatcher remain separate entry points.

## Plan review before implementation

Select **Create a plan for independent review** in the launch panel for work with ambiguous acceptance criteria, multiple components, or costly side effects. Enter the public task and choose distinct planner and reviewer profiles. A normal implementation card can go straight to its worker.

An orchestrator can also call `kanban_workbench_review` with action `create_plan`, a `title` and a public `scope`. The plan waits for that routing card to finish. When creating implementation cards, pass the returned `plan_card` ID in their native `parents` list. The dashboard offers the same dependency under **Wait for plan or review card**. Multiple workers can depend on the same plan.

The planner submits the full proposal with `submit_plan`. The assigned reviewer sees the numbered revision and asks whether all proposed checks could pass while the reported problem still happens. The reviewer can use `kanban_request_changes` with a concrete reason. Hermes returns the card to the planner and includes the finding on the next submission and review. The reviewer completes the plan with `approve_plan`, its current `revision`, and supporting `proof`. The card records the approved text as its result. Linked workers receive that revision when they start. Implementation cards retain their own patch review and public checks.

For a material change in scope or acceptance criteria, reopen the approved plan to **Ready** on the board, then edit it. Hermes retracts dependent work and returns the plan to its author. A new submission and approval release the linked work again.

## GitHub, local Git and Forgejo

The repository inventory belongs to the Hermes user. Its location is `plugin-data/kanban-workbench/repositories.json` under the default Hermes root. These entries illustrate the format. Use the checkout and branch on the machine that runs the board.

```json
{
  "homelab-local": {
    "kind": "git",
    "path": "/srv/git/my-project",
    "base": "refs/heads/main"
  },
  "homelab-forge": {
    "kind": "forgejo",
    "origin": "https://forge.example.test",
    "repository": "team/my-project",
    "checkout": "/srv/git/my-project",
    "base_branch": "main",
    "required_checks": ["unit-tests", "lint"],
    "token_env": "FORGEJO_READ_TOKEN"
  }
}
```

Set the exact Forgejo commit-status contexts published by your CI. The list is the Workbench policy. Server-side branch protection is administered separately. Public or anonymous repositories may omit `token_env`. A private Forgejo accepts a read token from the named environment variable over HTTPS. A private CA can be configured with `ca_file`. The reader uses only GET, follows no redirects, and reads every status page. An unreachable forge, a missing check, or an unknown mergeability result prevents a passing review.

In **Use repository worktree template**, choose **Local Git or Forgejo** and enter the registered name, checkout root, branch and fix key. The fork checks the root against the registered Git repository. Hermes owns worktree creation when a worker eventually runs. The fork checks active registered cards on the same board for duplicate fix keys and branches. **Shared PR review group** identifies sibling cards for the same delivery in that repository. A handoff atomically adds native dependencies for waiting siblings. New siblings join the hold until the reviewed card closes. If a sibling is already running or adding an edge would introduce a cycle, the handoff explains the conflict. **Wait for review card** also accepts a single explicit dependency.

In **Repository evidence**, record the card, target, reviewer, and (for Forgejo) PR number. The handoff pins the head and base. A passing review requires the assigned reviewer name, matching head and pasted verification output. For local Git, the reader finds the worktree for the card branch, checks that it is clean and verifies that the branch contains the configured base. Bare repositories can supply commit and ancestry evidence. For Forgejo, the reader verifies an open, mergeable PR and passing statuses on the reviewed head, then rereads the PR. If the head, base or target changes, record a new handoff and verify again. A typed reviewer name is an attribution within the trusted board. It does not authenticate a Forgejo identity.

Workbench checks review at native completion. It validates repository evidence before the write transaction and compares the run, card status, contract, latest handoff and latest proof again inside the transaction. A one-use database grant is consumed by the terminal update and cannot survive a failed commit. A client without the plugin cannot mark an enrolled card done or archive an unfinished one. A previously completed card can be archived normally. An administrator with database schema access can alter these controls. A forge can advance after the final read. Host-side push and merge protection remains a separate control.

### Worker and CLI paths

For a card bound to a repository, the implementer's normal `kanban_request_review` records the candidate commit, runs the registered public checks, and sends the card to the named reviewer. Prose criteria on a repository with no required automated checks go to independent review on that commit. Use the explicit `kanban_workbench_review` handoff to select a target or an unbound PR number. The reviewer inspects the revision, records a `pass` with the full commit and verification output, then calls `kanban_complete`. Dashboard reviews remain trusted operator actions.

On boards carrying the legacy local acceptance gate, the fork checks its saved contract before an implementation claim. A missing or invalid executable contract blocks the card and queues an orchestrator notice explaining what needs attention. The orchestrator can provide the required checks or arrange a separate independent review for an existing draft. A strict delivery worker missing its required worktree and branch also receives this pre-dispatch check.

The **Require review on all cards of this board** control extends this rule to existing unfinished cards and future cards created through any normal client, including `local-only` worker cards. It is intended for repository-delivery boards where every card can supply revision evidence. The default scope is cards with a Workbench repository binding or handoff. For an existing 0.1 board, `cli.py --board NAME upgrade-reviews` installs the database guard immediately. Enabled gateway maintenance also upgrades boards it visits.

`python kanban.py complete CARD_ID --result "Reviewed"` runs the native Hermes CLI with the fork's verifier loaded. Clients without a verifier are denied by the enrolled board. The same entry point accepts native Kanban CLI arguments.

### Interrupted workers

The plugin adapts the in-process dispatcher's dead-worker and expired-lease paths. A confirmed exit 130 is recorded as `interrupted`. The card returns to its original lane, the old run ends once, and the existing failure count is preserved. A managed receipt must match the run, claim and PID, or the dispatcher must have a reaped process status. A per-task log trailer alone lacks that provenance. Other crashes, protocol exits, rate limits and terminal provider errors keep their native treatment. The dispatcher process must load the plugin for this behavior.

**Raise retry limits below two on this board** raises explicit limits of zero or one for open and future cards. Higher limits and native defaults are preserved. This option also works through `cli.py --board NAME enable-retry-floor`.

### Respawn after a PR closes

The fork includes Dev's state resolver from commit `4564d894d5cd72809b8efaa793d1b339a3c03b6a`. The adapter invokes it when the newer Hermes guard returns `active_pr`. Every GitHub PR linked in the 24-hour comment window must report MERGED or CLOSED for the state-based hold to lift. An open PR, unrecognized response, missing credential or timeout keeps the hold. The existing handoff waiver, review lane and higher-priority guards retain their behavior. Each lookup has a five-second timeout. Results, including failures, are cached for up to five minutes and 128 identities. A recently reopened PR may retain its cached terminal state until expiry. A real lift writes one audit event per comment generation and terminal PR set. Dry runs write none. The adapter checks the native guard and the comment set again after a terminal lookup. [Dev's source PR](https://github.com/rcmiller01/hermes-agent/pull/1)

The GitHub and Forgejo repository templates search open PRs before admitting a new card. A matching branch on the configured source repository or an exact `Workbench-Fix: ISSUE-KEY` line in an open PR prevents duplicate work. A same-named branch on an unrelated fork does not reserve the branch in the target repository. A GitHub contract may explicitly target an existing PR. GitHub uses the assignee profile's credential routing. The same guard also recognizes pull request links under registered Forgejo repository origins. Restart the plugin process after changing that inventory.

## Pre-launch budget

Choose the assigned profile, forecast scope and count of comparable items. Preview both routes. A job with ten similar implementation tasks would use ten items. Team scope assumes the configured reviewer route represents the frontier roles. Use individual role forecasts for mixed routes. A fallback is an explicit selection for a new or existing frontier card. An existing-card switch requires an individual, priced quote for its current role. The override takes effect on the next dispatch. The worker checks the approved route before its supported Hermes transport calls. Descendants inherit a quoted team route unless explicitly quoted for themselves. The fork refuses a missing, expired, reused or unpriced fallback quote. Forecasts advise on available balances. The separate, optional worker token policy below reserves capacity. Provider balances are advisory.

OpenRouter uses the lower of the available account balance and key allowances returned by Hermes. The initial Astra estimate uses 20 historical Quick10 per-item observations. The displayed range scales the empirical 20th and 80th percentiles. Three eligible completed live jobs replace that seed for the same board, scope and model. This comparison assumes a similar workload. It is not a calibrated project-wide probability interval.

Subscription forecasts use the quota windows exposed by Hermes for OpenAI Codex or Anthropic. For learning, select exclusive use only when the account will really be used exclusively, including outside Hermes. The collector matches run receipts, model, provider, profile, plan and reset window. It requires timely before/after samples and skips shared or ambiguous jobs. An unchanged coarse usage meter provides no positive training observation. The percentage estimate stays unavailable until three eligible observations exist. Means of locating a credential or account can vary by Hermes version. The test suite supplies simulated quota readings.

## Scheduling and offline visibility

The board shows scheduled cards with their release time, blocked reasons, repeated crashes grouped by card/exit code, and the oldest running and blocked cards per assignee. Scheduled releases retain unfinished dependency gates. The plugin performs maintenance on dispatch ticks. An offline host releases due cards on its next maintenance pass.

Using the Python from the matching Hermes environment:

```text
python cli.py --board default schedule CARD_ID --at 2026-12-07T09:00:00-05:00 --reason "Digest release"
python cli.py --board default maintain
python cli.py --board default snapshot board-status.json
```

The snapshot command reads a consistent SQLite transaction and atomically replaces one JSON file. It includes card IDs, titles, assignees, statuses, timestamps and the snapshot time. Card bodies, logs, proof and credentials are excluded. An optional `plugin-data/kanban-workbench/replicas.json` maps the absolute source board database path to an absolute JSON path on an already mounted private share. Maintenance refreshes the replica; an offline machine leaves the last completed snapshot readable with its timestamp. Use a dedicated new filename. An existing file bearing another source identity is refused. The package does not configure a Plex destination or change share permissions.

## Package layout and validation

The archive's `kanban-workbench/` directory is the Python plugin for the Hermes user-plugin directory. Its `desktop/plugin.js` is the separate Desktop entry for a user desktop plugin named `kanban-workbench`. Activation is separate from extracting the archive. No live deployment is part of this package.

Run `python -B test_fork.py`, `python -B test_audit.py` and `python -B -m pytest -q test_dev_respawn.py` next to the extracted plugin using a Python environment that can import the matching Hermes installation. These tests exercise the native worker tools, dispatcher accounting, separate CLI processes, disposable Git worktrees and simulated forge and quota responses. Dev's tests use the real ported guard with the GitHub transport replaced. The web and Desktop JavaScript entry points were syntax-checked; Desktop rendering and the Mac service still require a deployment smoke test.

The gateway adapter combines consecutive crashes of the same task and exit type in one delivery. After a successful passive delivery, repeat crash pings for the same subscription, card and exit type are suppressed for five minutes within that gateway process. Terminal notices and agent wake processing retain their normal handling. The native board overview groups crash counts over 24 hours. External Grokbot sweeps have their own notification policy. Related cards with unrelated branch names need a declared group or dependency. Server-side branch protection, permissions and direct pushes also remain outside the fork.

The Python adapters use internal Hermes interfaces. Restart a process after changing or disabling the integration. Unloading a UI page does not remove runtime adapters or database policy. Database policy intentionally continues to protect cards when a verifier is absent.

## Delivery policies in 0.3

The Workbench launcher starts with the repository template selected. Use the GitHub owner/repository or PR URL for GitHub. In the queue panel, **Set profiles requiring a repository worktree** applies to chosen implementer profiles at the native Ready-to-Running claim. The queue view explains a refused unmanaged checkout. Planner and other profiles retain their own policies. Branch and fix ownership is scoped to the board and survives repository aliases pointing at the same Git common directory for newly registered cards. An old card without a recorded common directory is checked by its saved checkout path. Named siblings must share a review group or explicit dependency. A native GitHub-only card from before this version keeps its original contract until separately enrolled.

New GitHub template cards require the assigned review and repository-required CI on the same PR. GitHub credentials follow the assignee profile recorded at launch. Forgejo and GitHub review compare base ancestry using objects in the registered local checkout. An operator can declare additional protected branch patterns with `protected_branches` in a registered target. Workbench never fetches missing Git objects. For enrolled workers, the tool hook refuses structured PR merges and common direct CLI merges, implicit pushes and pushes outside the assigned branch. Server-side restrictions on arbitrary scripts, independently issued merges or pushes, and other clients require forge permissions.

A second review shows the previous finding, whether the commit changed, the new base, changed named checks and the diff. The reviewer's first turn receives up to 4,000 characters of the incremental diff. The worker tool's **compare** action returns up to 32 KiB and the pinned commits for full inspection. A stale pass after **request changes** cannot close the card. In the dashboard, single-card compound edits commit with the native lifecycle transition. Blocking a card in the dashboard requires a visible reason. Legacy cards can still have missing historical reasons.

## Executable public acceptance

A registered local Git or Forgejo target may declare `public_checks` entries containing a unique name, a locally installed digest-pinned Docker image and an argv array. Set `require_public_cases` to true to require a planner-authored fenced `workbench-cases` JSON block in each card description. The JSON maps registered check names to lists of public examples. Workbench freezes the contract when the template creates the card. The verifier exports the submitted Git commit and mounts the examples as read-only JSON at the path in `WORKBENCH_PUBLIC_CASES`. The image must provide /bin/sh and tar. The check runs as an unprivileged user with no network, read-only root, memory, process and time limits.

A worker's first public failure returns the failing check and a bounded output excerpt. Repeating a submission for the same run and SHA is idempotent. Another failing revision on the same check creates a planner prerequisite. The card's repair limit eventually routes it to human input. Passing submission admits review. The native completion path reruns the frozen checks and rechecks the revisions. A regression on a claimed reviewer run goes back through request-changes. Image or runner unavailability holds the card. The fork ships no benchmark tasks, hidden tests, solutions or project-specific test suites.

## Metering, budgets and inference slots

The worker plugin records primary conversation transport calls by board, card, run, profile, provider and model. The usage panel shows reported input/output, cache tokens, known OpenRouter dollars, attempts, admission, queue and transport times, rolling five- and 24-hour totals, and UTC calendar-day totals. Native session totals on a selected card are displayed separately from the call ledger. A reused session is flagged as shared. Unknown or missing usage stays unknown. TTFT measures the first supported assistant-text event after admission; providers or tool-only responses without that event have no TTFT. Queueing and tool execution have separate states. Prompt text and provider credentials are absent from the call ledger.

Configure the optional `plugin-data/kanban-workbench/call-policy.json` under the default Hermes root on the worker host. Board keys are absolute runtime database paths. Endpoint keys are the workers' exact base URLs, without a trailing slash. For example:

```json
{
  "boards": {
    "/path/to/board.db": {"tokens": 5000000, "max_output": 8192, "review_reserve": 30000, "reviewers": ["reviewer"]}
  },
  "endpoints": {"http://llm.example.test:8080/v1": {"slots": 2, "wait_seconds": 120}}
}
```

A SQLite transaction reserves estimated prompt tokens plus capped output before sending. All measured roles on that board draw on one token pool over its lifetime. Pending reviews with measured diffs can increase the reserve. Completed calls settle to provider-reported tokens. Where a dispatched outcome is unknown, its reservation is retained. Prompt size is estimated and provider-side retries or auxiliary model paths may incur additional usage. The token policy cannot impose a hard provider bill or subscription ceiling. Slot ownership uses independent OS-backed SQLite write locks per endpoint slot. Processes on the same worker host and Hermes root share them. Separate hosts or distinct URL aliases require a shared inference scheduler to enforce one physical limit.

For shared forecast accounts, `allowance-pools.json` maps provider to a profile-to-pool map, for example `{"openrouter":{"planner":"team-key","reviewer":"team-key","orchestrator":"team-key"}}`. Previews show high estimates committed to other quoted open jobs in that pool. These estimates can include spend already reflected by the latest account balance. They provide an advisory comparison. Workbench cannot reserve a vendor's external account capacity. Provide an optional job deadline for a pace estimate after comparable samples exist. A quoted subscription reset can be selected as the start time. Switching a quoted existing frontier card requires a current, priced estimate. The route guard applies to these worker transports when the plugin is loaded. Other clients and provider-internal routing remain outside the guard.

The web board uses a snapshot cursor for changed cards and graph neighbors, along with a compact ordering manifest. It recovers with a full read for structural changes, missing cards, filter changes or expired refresh state. It reconciles time-sensitive diagnostics periodically. Desktop uses the queue and usage panels. To read a replica offline, open the packaged **offline.html** in a browser and select the snapshot JSON. The viewer shows its timestamp and supports filtering without a server connection.

## Ready time and orchestrator notices

The Ready column measures time since the card most recently entered Ready. A reviewer's request for changes starts a fresh wait. Existing cards use their Hermes event history. New transitions are recorded in the board database, including transitions made by CLI and worker processes.

An actionable block queues a Ready notice card for the configured orchestrator. An assigned, unclaimed card queues one when its Ready wait reaches the configured timeout. The source card's history records the recipient, notice ID and lane entry. A new entry into the same lane can produce a new notice. A notice never creates another notice. A block reason beginning with “Superseded by …” (also supported as a separate sentence), or block event metadata identifying a replacement, suppresses escalation of that episode.

When consecutive failures trip the circuit breaker, the orchestrator owns one recovery notice for that incident. Verify the correction and call `kanban_workbench_review` with action `retry_source` and the evidence in `proof`. The action resumes the original card in its previous lane. One recovery retry is available per implementation or review phase. If the breaker trips again in the same phase, the next notice goes directly to Needs input. A recovery worker that crashes twice also goes to Needs input. The board records that escalation on the source. A notice can close when its source has left the incident, including through formal supersession. Existing boards reconcile previously closed notices whose sources are still blocked.

Dispatcher admission checks that the worker resolves the database that owns the claim. An unresolved mismatch stops the tick before it spends a card attempt.

Set **Ready timeout (seconds)** under **Orchestration settings**, or edit the Hermes profile's `config.yaml`. The default timeout is 1,800 seconds and the default recipient is the `orchestrator` profile.

```yaml
kanban:
  orchestrator_profile: orchestrator
  diagnostics:
    stranded_threshold_seconds: 1800
```

The native block hook handles committed blocks. Dispatcher ticks reconcile missed hooks and expired waits. An open Workbench web tab also checks on load and every 30 seconds. If both the dispatcher and the tab are offline, the next check picks up cards still waiting. The dashboard can queue a notice while workers are offline. A dispatcher and a worker for the configured orchestrator profile are needed to act on it.

Select **Superseded** on an unclaimed blocked card and enter its replacement card ID. Workbench archives the obsolete attempt, records both IDs in card history and transfers outstanding dependencies to the replacement. **Show archived** includes the original card and its replacement in the drawer.
