"""Connect native worker transitions to the review policies installed on this board."""
from functools import wraps
from pathlib import Path

from hermes_cli import kanban_db as kb


def legacy_body(conn, task):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='local_gate_guard'").fetchone():
        return None
    row = conn.execute("SELECT body FROM local_gate_cards WHERE task=?", (task,)).fetchone()
    return row[0] if row else None


def legacy_adapter(conn, body):
    if "```hermes-check" not in body:
        raise ValueError("This board's legacy acceptance gate requires a hermes-check block. "
                         "Have the orchestrator reconcile the prose criteria with that gate before dispatch.")
    try:
        from hermes_cli import personal_public_gate as gate
    except (ImportError, KeyError) as exc:
        raise ValueError("The legacy acceptance gate is installed on the board but its worker adapter is unavailable.") from exc
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    if not path or Path(path).resolve() != gate.LIVE.resolve():
        raise ValueError("The legacy acceptance adapter is configured for a different board.")
    try:
        gate.contract(body)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid legacy acceptance contract: {exc}") from exc
    return gate


def install(loader):
    claim = kb.claim_task
    if getattr(claim, "_workbench_handoff", False):
        return
    reviews = loader.module("reviews")
    forges = loader.module("forges")

    def routing_issue(conn, task_id, expected):
        card = kb.get_task(conn, task_id)
        if not card or card.status != "ready" or (expected and expected != card.assignee):
            return None
        body = legacy_body(conn, task_id)
        if body is not None:
            try:
                legacy_adapter(conn, body)
            except ValueError as exc:
                return str(exc)
        _, binding = reviews.latest(conn, task_id, "workbench_repository")
        if binding and not binding.get("github"):
            cfg = forges.targets().get(binding["target"])
            if cfg and cfg.get("require_public_cases"):
                try:
                    cases = reviews.public_contract(cfg, card.body)
                except ValueError as exc:
                    return str(exc)
                if cases != binding.get("public_checks"):
                    return "The saved public checks differ from the required repository checks. Ask the orchestrator to reconcile the card."
        if card.assignee in loader.module("operations").strict_workers(conn):
            if card.workspace_kind != "worktree" or not card.workspace_path or not conn.execute(
                    "SELECT 1 FROM wb_fixes WHERE task=? AND branch=?", (task_id, card.branch_name)).fetchone():
                return "This delivery worker requires a registered worktree and branch. Ask the orchestrator to bind the repository."
        return None

    @wraps(claim)
    def checked_claim(conn, task_id, **kwargs):
        expected = kwargs.get("expect_assignee")
        if routing_issue(conn, task_id, expected):
            with kb.write_txn(conn):
                # Re-read under the write lock in case another dispatcher claimed or repaired it.
                reason = routing_issue(conn, task_id, expected)
                if reason:
                    changed = conn.execute("""UPDATE tasks SET status='blocked',block_kind='needs_input'
                        WHERE id=? AND status='ready' AND current_run_id IS NULL AND claim_lock IS NULL""", (task_id,))
                    if changed.rowcount:
                        kb._append_event(conn, task_id, "blocked", {"reason": reason, "kind": "needs_input"})
            if reason:
                # The periodic sweep also recovers a process exit between the block and its notice.
                path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
                loader.module("attention").sweep(path, task_id=task_id)
                return None
        return claim(conn, task_id, **kwargs)

    def adapt(method):
        @wraps(method)
        def transition(conn, task_id, **kwargs):
            run = kwargs.get("expected_run_id")
            if not run:
                return method(conn, task_id, **kwargs)
            body = legacy_body(conn, task_id)
            gate = legacy_adapter(conn, body) if body is not None else None

            if method.__name__ == "request_review":
                _, binding = reviews.latest(conn, task_id, "workbench_repository")
                if binding:
                    card = kb.get_task(conn, task_id)
                    prior_id, prior = reviews.latest(conn, task_id, "workbench_handoff")
                    reviewer = kwargs.get("reviewer") or prior.get("reviewer") or "reviewer"
                    def owner():
                        current = kb.get_task(conn, task_id)
                        if (current.current_run_id != run or current.status != "running"
                                or current.assignee != card.assignee or reviewer == current.assignee
                                or kb._retry_status_for_run(conn, task_id, run) != "ready"):
                            raise ValueError("A handoff requires the active implementation run and an independent reviewer.")
                        return run
                    owner()
                    target = binding["target"]
                    number = binding.get("number") or (prior.get("number") if prior.get("target") == target else None)
                    if not number and binding.get("github"):
                        from hermes_cli import kanban_pr_acceptance as native
                        url = (kwargs.get("metadata") or {}).get("published_pr", "")
                        match = native._PR.fullmatch(url) if isinstance(url, str) else None
                        if match and match[1] == binding["github"]:
                            number = int(match[2])
                    evidence = reviews.inspector(conn, task_id, forges)(target, number, branch=binding.get("branch"))
                    if binding.get("branch") and binding["branch"] != evidence["branch"]:
                        raise ValueError("The candidate branch differs from the registered branch.")
                    failed_id, _ = reviews.latest(conn, task_id, "workbench_public_failure")
                    if ((failed_id or 0) > (prior_id or 0) or prior.get("submitted_run") != run or prior.get("reviewer") != reviewer
                            or prior.get("revision") != reviews.fingerprint(evidence) or prior.get("target") != target):
                        reviews.handoff(conn, task_id, target, number, reviewer, evidence,
                                       loader.module("runtime").enroll, owner,
                                       loader.module("operations").hold_review_group, forges)
                    kwargs["reviewer"] = reviewer

            if gate and not conn.execute("SELECT 1 FROM sqlite_temp_master WHERE name='local_gate_admit'").fetchone():
                return gate.native_call(method, conn, task_id, **kwargs)
            return method(conn, task_id, **kwargs)
        return transition

    checked_claim._workbench_handoff = True
    kb.claim_task = checked_claim
    kb.request_review = adapt(kb.request_review)
    kb.complete_task = adapt(kb.complete_task)
