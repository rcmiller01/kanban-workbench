"""Apply ancillary fields inside the native status operation's write transaction."""
import sqlite3
from hermes_cli import kanban_db as kb


def update(conn, task, p, board, transition):
    values = {}
    events = []
    if p.title is not None:
        if not p.title.strip():
            raise ValueError("Title cannot be empty.")
        values["title"] = p.title.strip()
    if p.body is not None:
        values["body"] = p.body
    if values:
        events.append(("edited", {"fields":list(values)}))
    if p.priority is not None:
        values["priority"] = p.priority
        events.append(("reprioritized", {"priority":p.priority}))
    if p.clear_model_override or p.model_override is not None:
        model, provider = kb._validate_model_override(None if p.clear_model_override else p.model_override, p.provider_override)
        values.update(model_override=model,provider_override=provider)
        events.append(("model_override_set", {"model":model,"provider":provider}))
    if p.clear_reasoning_effort or p.reasoning_effort is not None:
        effort=kb.normalize_reasoning_effort(None if p.clear_reasoning_effort else p.reasoning_effort)
        values["reasoning_effort"]=effort
        events.append(("reasoning_effort_set",{"reasoning_effort":effort}))
    overrides=bool({"model_override","reasoning_effort"} & values.keys())
    assign=p.assignee is not None and (p.status!="review" or not p.assignee)
    if assign:
        values["assignee"]=kb._canonical_assignee(p.assignee or None)
    def apply(status,lock,prior):
        if overrides and (p.status or status)=="archived":
            raise ValueError("Cannot set a model or reasoning override on an archived card.")
        changes=values.copy()
        if assign:
            if status=="running" and lock and p.status!="review":
                raise RuntimeError("Cannot reassign a claimed worker.")
            if prior!=values["assignee"]:
                changes.update(consecutive_failures=0,last_failure_error=None)
        if changes:
            conn.execute("UPDATE tasks SET "+", ".join(k+"=?" for k in changes)+" WHERE id=?",(*changes.values(),task))
        for event, payload in events:
            kb._append_event(conn,task,event,payload)
        if assign:
            kb._append_event(conn,task,"assigned",{"from":prior,"assignee":values["assignee"]})

    if p.status is None:
        with kb.write_txn(conn):
            row=conn.execute("SELECT status,claim_lock,assignee FROM tasks WHERE id=?",(task,)).fetchone()
            if row is None: raise ValueError("Card disappeared during edit.")
            apply(*row)
    elif not values:
        transition()
    else:
        # TEMP: only this request's connection can see the trigger. The native
        # mutator retains its own transaction, claim fence and after-commit hooks.
        error=[]
        applied=False
        def apply_once(tid,status,lock,prior):
            nonlocal applied
            if tid!=task or applied: return
            applied=True
            try:
                apply(status,lock,prior)
            except Exception as exc:
                error.append(exc)
                raise
        conn.create_function("wb_apply_edit",4,apply_once)
        conn.execute("""CREATE TEMP TRIGGER wb_joint_edit AFTER UPDATE OF status ON main.tasks
                        BEGIN SELECT wb_apply_edit(NEW.id,OLD.status,OLD.claim_lock,OLD.assignee); END""")
        try:
            transition()
        except sqlite3.OperationalError:
            if error: raise error[0]
            raise
        finally:
            conn.execute("DROP TRIGGER temp.wb_joint_edit")
            conn.create_function("wb_apply_edit",4,None)
    if values:
        kb.notify_task_updated(conn,task,list(values),board=board)
