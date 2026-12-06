"""Kanban Workbench integration with the dispatcher and worker processes."""
import importlib.util
from pathlib import Path
import threading
import time
import logging
import json
import os
import sqlite3
from contextlib import closing

spec=importlib.util.spec_from_file_location("workbench_loader",Path(__file__).with_name("loader.py"))
loader=importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)
_lock=threading.Lock()
_active=set()
_last={}

REVIEW_GUIDANCE = (
    "Review the pinned diff against the card. For behavior changes, trace the affected caller "
    "through to the observable result. Cite a public check or observation that distinguishes "
    "the original behavior from the fix. Check for regressions in nearby callers and, where "
    "relevant, failure handling, retries and side effects. Assess readability, unnecessary "
    "complexity and fit with existing code. Record concrete findings with their impact. "
    "Request changes for material defects or missing evidence needed to verify a requirement. "
    "On re-review, account for each prior blocker with evidence for this revision. "
    "Keep optional cleanup advisory."
)

def tick(board=None, dry_run=False, **kwargs):
    if dry_run: return
    from hermes_cli import kanban_db as kb
    db=Path(kb.kanban_db_path(board=board)).resolve()
    with _lock:
        if db in _active or time.monotonic()-_last.get(db,0)<25: return
        _active.add(db)
        _last[db]=time.monotonic()
    def run():
        try:
            if db.is_file():
                try:
                    loader.module("attention").sweep(db, board=board)
                except Exception:
                    logging.getLogger(__name__).exception("Workbench attention check failed")
                for module, method in (("runtime","upgrade_board"),("operations","release_due"),
                                       ("replica","refresh"),("budget","collect")):
                    try:
                        getattr(loader.module(module),method)(db)
                    except Exception as exc:
                        logging.getLogger(__name__).warning("Workbench %s failed (%s)",method,type(exc).__name__)
        except Exception as exc:
            logging.getLogger(__name__).warning("Kanban workbench maintenance failed (%s)",type(exc).__name__)
        finally:
            with _lock: _active.discard(db)
    threading.Thread(target=run,name="kanban-workbench-maintenance",daemon=True).start()

def gate_worker(tool_name, args, **kwargs):
    if tool_name != "kanban_complete":
        from agent.delegation_context import owned_kanban_task
        task=owned_kanban_task()
        if task and loader.module("delivery").applies(tool_name):
            from hermes_cli import kanban_db as kb
            db=Path(kb.kanban_db_path()).resolve()
            with closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=1)) as conn:
                _,binding=loader.module("reviews").latest(conn,task,"workbench_repository")
                if binding.get("branch"):
                    message=loader.module("delivery").check(tool_name,args,binding["branch"])
                    if message: return {"action":"block","message":message}
        return
    from hermes_cli import kanban_db as kb
    task = str(args.get("task_id") or os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    if not task:
        return
    db = Path(kb.kanban_db_path(board=args.get("board"))).resolve()
    if not db.is_file():
        return
    try:
        with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True, timeout=1)) as conn:
            reviews = loader.module("reviews")
            if reviews.latest(conn,task,"workbench_plan_created")[0]:
                return {"action":"block","message":"Use approve_plan to complete a reviewed plan."}
            if loader.module("runtime").board_requires_review(conn) or reviews.latest(conn, task, "workbench_repository")[0] or reviews.latest(conn, task, "workbench_handoff")[0]:
                reviews.verify(conn, task, reviews.inspector(conn,task,loader.module("forges")))
    except ValueError as exc:
        return {"action":"block", "message":str(exc)}
    except Exception:
        return {"action":"block", "message":"Workbench could not verify repository evidence. Retry after the board or repository is available."}

def register(ctx):
    loader.module("handoff").install(loader)
    loader.module("calls").install()
    integration = loader.module("runtime")
    loader.module("attention").install_diagnostics()
    integration.install_dispatch()
    integration.install_notices()
    integration.install_respawn(loader.module("kanban_active_pr"),loader.module("forges"))
    integration.install_review(loader.module("reviews"), loader.module("forges"))
    loader.module("worker_review").register(ctx,loader)
    ctx.register_hook("kanban_task_blocked",loader.module("attention").on_blocked)
    ctx.register_hook("on_kanban_dispatch_tick",tick)
    ctx.register_hook("pre_tool_call",gate_worker)
    ctx.register_hook("pre_llm_call",review_context)

def review_context(is_first_turn=False,**kwargs):
    if not is_first_turn:
        return
    identity=loader.module("calls").owner()
    if not identity:
        return
    db,task,run,profile=identity
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    reviews=loader.module("reviews")
    with kbc.connect_closing(Path(db)) as conn:
        guidance=loader.module("plans").context(conn,task,run,profile)
        if guidance:
            return {"context":guidance}
        _,handoff=reviews.latest(conn,task,"workbench_handoff")
        if handoff.get("reviewer")!=profile or kb._retry_status_for_run(conn,task,run)!="review":
            if kb._retry_status_for_run(conn,task,run)=="ready":
                parents=loader.module("plans").approved_parents(conn,task)
                if parents:
                    return {"context":"Approved implementation plans:\n"+json.dumps(parents,ensure_ascii=False)}
            return
        delta=reviews.compare(conn,task,loader.module("forges"))
        if delta["previous"] is None:
            return {"context": REVIEW_GUIDANCE}
        details={key:delta.get(key) for key in ("same_commit","base_changed","finding","changed_checks","unavailable")}
        details["previous_head"]=delta["previous"]["revision"]["head"]
        details["current_head"]=handoff["revision"]["head"]
        patch=delta.get("patch")
        details["patch_preview"]=patch[:4000] if patch else patch
        details["truncated"]=bool(delta.get("truncated") or patch and len(patch)>4000)
        return {"context": REVIEW_GUIDANCE + "\nReview changes since the last submission. Use kanban_workbench_review compare or inspect the pinned checkout for more.\n"+json.dumps(details,ensure_ascii=False)}
