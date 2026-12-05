"""Text plan revisions on native Kanban cards. Children use normal Hermes dependencies."""
from hashlib import sha256

from hermes_cli import kanban_db as kb


def state(conn, task):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_plan'").fetchone():
        return None
    row = conn.execute("SELECT * FROM wb_plan WHERE task=?", (task,)).fetchone()
    return dict(row) if row else None


def approved_parents(conn, task):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_plan'").fetchone():
        return []
    return [dict(row) for row in conn.execute("""SELECT p.task,p.revision,p.draft AS plan FROM task_links l
        JOIN wb_plan p ON p.task=l.parent_id JOIN tasks t ON t.id=p.task
        WHERE l.child_id=? AND t.status IN ('done','archived') AND p.approved_run IS NOT NULL
        ORDER BY p.task""", (task,))]


def terminal_guard(conn):
    conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_plan_finish BEFORE UPDATE OF status ON tasks
        WHEN NEW.status IN ('done','archived') AND OLD.status != NEW.status
        AND NOT (OLD.status='done' AND NEW.status='archived')
        AND NOT (OLD.status='blocked' AND NEW.status='archived' AND EXISTS (
            SELECT 1 FROM task_events e JOIN tasks t ON t.id=json_extract(e.payload,'$.replacement')
            WHERE e.task_id=OLD.id AND e.kind='workbench_superseded' AND t.id!=OLD.id AND t.status!='archived'
            AND e.id=(SELECT MAX(id) FROM task_events WHERE task_id=OLD.id)))
        AND EXISTS (SELECT 1 FROM wb_plan WHERE task=OLD.id)
        AND NOT EXISTS (SELECT 1 FROM wb_plan WHERE task=OLD.id AND NEW.status='done'
            AND OLD.status='running' AND OLD.assignee=reviewer AND approved_run=OLD.current_run_id
            AND NEW.result=draft)
        BEGIN SELECT RAISE(ABORT,'The assigned reviewer must approve this plan revision.'); END""")


def enroll(conn, task, planner, reviewer):
    if not conn.in_transaction:
        raise RuntimeError("Create a reviewed plan in the card creation transaction.")
    if not planner or not reviewer or planner == reviewer:
        raise ValueError("Choose distinct planner and reviewer profiles.")
    conn.execute("""CREATE TABLE IF NOT EXISTS wb_plan (
        task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE, planner TEXT NOT NULL,
        reviewer TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, draft TEXT,
        submitted_run INTEGER, approved_run INTEGER)""")
    # Enforce the boundary even for native CLI and dashboard writers without the plugin.
    terminal_guard(conn)
    conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_plan_handoff BEFORE UPDATE OF status ON tasks
        WHEN NEW.status='review' AND OLD.status!='review'
        AND EXISTS (SELECT 1 FROM wb_plan WHERE task=OLD.id)
        AND NOT EXISTS (SELECT 1 FROM wb_plan WHERE task=OLD.id AND NEW.assignee=reviewer
            AND ((OLD.assignee=planner AND submitted_run=OLD.current_run_id)
                 OR (OLD.assignee=reviewer AND submitted_run IS NOT NULL)))
        BEGIN SELECT RAISE(ABORT,'Submit the plan to its assigned reviewer.'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_plan_scope BEFORE UPDATE OF title,body ON tasks
        WHEN (NEW.title IS NOT OLD.title OR NEW.body IS NOT OLD.body)
        AND EXISTS (SELECT 1 FROM wb_plan WHERE task=OLD.id AND submitted_run IS NOT NULL)
        AND (OLD.status IN ('done','archived','review') OR
             (OLD.status='running' AND OLD.assignee=(SELECT reviewer FROM wb_plan WHERE task=OLD.id)))
        BEGIN SELECT RAISE(ABORT,'Return the plan to the planner before editing its scope.'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_plan_scope_reset AFTER UPDATE OF title,body ON tasks
        WHEN NEW.title IS NOT OLD.title OR NEW.body IS NOT OLD.body
        BEGIN UPDATE wb_plan SET submitted_run=NULL, approved_run=NULL WHERE task=NEW.id; END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_plan_return AFTER INSERT ON task_events
        WHEN NEW.kind IN ('changes_requested','review_reopened')
        BEGIN UPDATE wb_plan SET submitted_run=NULL, approved_run=NULL WHERE task=NEW.task_id; END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_plan_reopen AFTER UPDATE OF status ON tasks
        WHEN OLD.status IN ('done','archived') AND NEW.status NOT IN ('done','archived')
        AND EXISTS (SELECT 1 FROM wb_plan WHERE task=NEW.id)
        BEGIN UPDATE wb_plan SET submitted_run=NULL, approved_run=NULL WHERE task=NEW.id;
        UPDATE tasks SET assignee=(SELECT planner FROM wb_plan WHERE task=NEW.id), result=NULL WHERE id=NEW.id; END""")
    existing = state(conn, task)
    if existing:
        if (existing["planner"], existing["reviewer"]) != (planner, reviewer):
            raise ValueError("This plan already has a different planner or reviewer.")
        return
    conn.execute("INSERT INTO wb_plan(task,planner,reviewer) VALUES(?,?,?)", (task,planner,reviewer))
    kb._append_event(conn, task, "workbench_plan_created", {"planner":planner,"reviewer":reviewer})


def context(conn, task, run, profile):
    plan = state(conn, task)
    if not plan:
        return None
    finding = conn.execute("""SELECT summary FROM task_runs WHERE task_id=? AND outcome='changes_requested'
        ORDER BY id DESC LIMIT 1""", (task,)).fetchone()
    previous = "\nLast reviewer challenge: " + finding[0] if finding and finding[0] else ""
    revision = f"\nPlan revision {plan['revision']}:\n{plan['draft']}" if plan["draft"] else ""
    lane = kb._retry_status_for_run(conn, task, run)
    if profile == plan["reviewer"] and lane == "review":
        return ("Challenge this plan before implementation. Could every proposed check pass while the "
                "reported problem still happens? Trace the caller to its observable outcome. Check the "
                "repo and runtime assumptions, what the public check demonstrates, and the evidence for "
                "work delegated to another component. Resolve the prior finding on re-review. "
                "Use kanban_request_changes with a concrete reason, or kanban_workbench_review "
                "action approve_plan with the revision number and your evidence." + revision + previous)
    if profile == plan["planner"] and lane == "ready":
        return ("Develop a reviewable plan. Identify the user-visible outcome, affected entry point, "
                "public check, verified environment and dependency assumptions. Address any reviewer "
                "challenge. Use kanban_workbench_review action submit_plan with the full revised plan."
                + revision + previous)
    return None


def create_from_routing_card(conn, task, args, check_owner):
    title = (args.get("title") or "").strip()
    scope = (args.get("scope") or "").strip()
    if not title or not scope:
        raise ValueError("Supply a plan card title and the public task scope.")
    planner = kb._canonical_assignee(args.get("planner") or "planner")
    reviewer = kb._canonical_assignee(args.get("reviewer") or "reviewer")
    key = "workbench-plan-" + task + "-" + sha256(title.encode()).hexdigest()
    with kb.write_txn(conn):
        check_owner()
        card = kb.get_task(conn, task)
        child = kb.create_task(conn,title=title,body=scope,assignee=planner,parents=[task],
                               tenant=card.tenant,project_source_task_id=task,
                               created_by=card.assignee,idempotency_key=key,completion_contract="local-only")
        if kb.get_task(conn,child).body != scope:
            raise ValueError("This routing card already created a plan with that title and a different scope.")
        enroll(conn,child,planner,reviewer)
    return {"plan_card":child,"planner":planner,"reviewer":reviewer}


def act(conn, task, run, action, args):
    with kb.write_txn(conn):
        plan = state(conn, task)
        card = kb.get_task(conn, task)
        if not plan or not card or card.current_run_id != run or card.status != "running":
            raise ValueError("This action needs the active run on a reviewed plan card.")
        lane = kb._retry_status_for_run(conn, task, run)
        if action == "submit_plan":
            if lane != "ready" or card.assignee != plan["planner"]:
                raise ValueError("Only the assigned planner can submit a revision.")
            draft = kb.redact_review_value(args.get("plan") or "")
            if not isinstance(draft,str) or not 0 < len(draft.strip()) <= 32000:
                raise ValueError("Supply the full plan in up to 32,000 characters.")
            draft = draft.strip()
            rev = plan["revision"]
            if plan["submitted_run"] == run and plan["draft"] != draft:
                raise ValueError("This run already submitted a different plan.")
            if plan["draft"] != draft or plan["submitted_run"] != run:
                rev += 1
                conn.execute("UPDATE wb_plan SET revision=?,draft=?,submitted_run=?,approved_run=NULL WHERE task=?",
                             (rev,draft,run,task))
                kb._append_event(conn,task,"workbench_plan_submitted",{"revision":rev,"plan":draft},run_id=run)
        else:
            rev = plan["revision"]
            proof = kb.redact_review_value(args.get("proof") or "")
            if (lane != "review" or card.assignee != plan["reviewer"] or not plan["submitted_run"]
                    or args.get("revision") != rev or not isinstance(proof,str) or not 0 < len(proof.strip()) <= 16000):
                raise ValueError("Approval requires the assigned reviewer, current revision and a review finding.")
            if plan["approved_run"] != run:
                conn.execute("UPDATE wb_plan SET approved_run=? WHERE task=?", (run,task))
                kb._append_event(conn,task,"workbench_plan_approved",{"revision":rev,"proof":proof.strip()},run_id=run)
    # Native transitions own their transactions and post-commit worker/dispatcher notifications.
    if action == "submit_plan":
        ok = kb.request_review(conn,task,reviewer=plan["reviewer"],expected_run_id=run,
                               summary=f"Plan revision {rev} submitted for challenge.")
    else:
        ok = kb.complete_task(conn,task,expected_run_id=run,result=plan["draft"],
                              summary=f"Approved plan revision {rev}. {proof.strip()}")
    if not ok:
        raise ValueError("The plan run changed before the transition. Refresh the card.")
    return {"revision":rev,"status":"review" if action=="submit_plan" else "done"}
