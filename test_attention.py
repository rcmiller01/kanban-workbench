"""Exercise the fork's native lifecycle hooks and HTTP routes in a disposable Hermes home."""
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from unittest.mock import patch

here = Path(__file__).resolve().parent
checks = []


def check(label, condition):
    assert condition, label
    checks.append(label)


def main(home):
    db = home / "kanban.db"
    os.environ.update(HERMES_HOME=str(home), HERMES_KANBAN_DB=str(db))
    plugin = home / "plugins/kanban-workbench"
    shutil.copytree(here / "kanban-workbench", plugin)
    (home / "config.yaml").write_text(
        "plugins:\n  enabled: [kanban-workbench]\nkanban:\n  dispatch_in_gateway: false\n"
        "  orchestrator_profile: night-lead\n  diagnostics:\n    stranded_threshold_seconds: 600\n")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    spec = importlib.util.spec_from_file_location("attention_test_api", plugin / "dashboard/plugin_api.py")
    api = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = api
    spec.loader.exec_module(api)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    attention = api._attention
    check("Orchestration settings save the timeout and reject zero",
          client.get("/orchestration").json()["stranded_threshold_seconds"] == 600
          and client.put("/orchestration", json={"stranded_threshold_seconds": 0}).status_code == 422
          and client.put("/orchestration", json={"stranded_threshold_seconds": 90}).json()["stranded_threshold_seconds"] == 90)


    def poll():
        response = client.post("/workbench/attention/check")
        response.raise_for_status()
        return response.json()["queued"]

    with kbc.connect_closing(db) as c:
        before = int(time.time()) - 5400
        tid = kb.create_task(c, title="Legacy review handback", assignee="worker")
        assert kb.claim_task(c, tid)
        assert kb.request_review(c, tid, reviewer="reviewer")
        assert kb.claim_review_task(c, tid)
        assert kb.request_changes(c, tid, reason="Add a caller check")[0]
        c.execute("UPDATE tasks SET created_at=? WHERE id=?", (before, tid))
        c.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='created'", (before, tid))
        since = c.execute("SELECT created_at FROM task_events WHERE task_id=? AND kind='changes_requested'", (tid,)).fetchone()[0]
        def cards():
            return {t["id"]: t for lane in client.get("/board").json()["columns"] for t in lane["tasks"]}
        card = cards()[tid]
        check("Legacy reviewer handback resets the Ready timestamp in both list and detail",
              card["ready_since"] == since == client.get("/tasks/"+tid).json()["task"]["ready_since"])
        check("Old card with a fresh review handback has no stranded warning or notice",
              not any(d["kind"] == "stranded_in_ready" for d in card.get("diagnostics", [])) and not poll())
        with patch.object(attention.time, "time", return_value=since+89):
            check("No notification one second before the configured timeout", not poll())
        with patch.object(attention.time, "time", return_value=since+90):
            with ThreadPoolExecutor(2) as pool:
                notices = [n for result in pool.map(lambda _: poll(), range(2)) for n in result]
            receipt = kb.get_task(c, notices[0])
            check("At exactly 90 seconds concurrent scans queue one notice for the configured orchestrator",
                  len(notices) == 1 and receipt.status == "ready" and receipt.assignee == "night-lead"
                  and tid in receipt.body and kb.get_task(c, tid).assignee == "worker")
            diag = next(d for d in cards()[tid]["diagnostics"] if d["kind"] == "stranded_in_ready")
            check("Dashboard warning uses the same configured threshold and Ready episode",
                  diag["data"]["age_seconds"] == 90 and diag["data"]["ready_since"] == since)
        check("An actionable block sends a notice through the native post-commit hook", 
              kb.block_task(c, tid, reason="Waiting for fixture access") and
              c.execute("SELECT count(*) FROM tasks WHERE created_by=? AND body LIKE ?",
                        (attention.SENDER,"%Waiting for fixture access%")).fetchone()[0] == 1)
        assert kb.unblock_task(c, tid)
        second = cards()[tid]["ready_since"]
        marker_id = c.execute("SELECT max(id) FROM task_events WHERE task_id=? AND kind=?", (tid,attention.MARKER)).fetchone()[0]
        assert kb.add_comment(c,tid,"worker","Unrelated progress note")
        check("A real re-entry starts a new episode and a comment preserves its timer",
              cards()[tid]["ready_since"] == second)
        with patch.object(attention.time, "time", return_value=second+90):
            check("A later Ready episode on the same source can independently notify", len(poll()) == 1)
        superseded = kb.create_task(c,title="Obsolete plan",assignee="planner")
        assert kb.block_task(c,superseded,reason="Preflight failed. Superseded by the verified plan.")
        human = kb.create_task(c,title="Active plan",assignee="planner")
        assert kb.block_task(c,human,reason="This plan is not superseded. Input required.")
        later = int(time.time()) + 7200
        with patch.object(attention.time,"time",return_value=later):
            check("Polling after reconnect leaves delivered notices and superseded blocks quiet", not poll())
        def receipts(task):
            return [json.loads(row[0]) for row in c.execute("SELECT payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id",(task,attention.RECEIPT))]
        check("Source history records one receipt per episode including an unblock in the same second",
              [x["lane"] for x in receipts(tid)] == ["ready","blocked","ready"] and receipts(tid)[-1]["episode"] == marker_id)
        check("Superseded is suppressed without suppressing a negative mention", not receipts(superseded) and len(receipts(human))==1)
        check("Notice cards never generate recursive notices",
              c.execute("SELECT count(*) FROM task_events e JOIN tasks t ON t.id=e.task_id WHERE e.kind=? AND t.created_by=?",
                        (attention.RECEIPT,attention.SENDER)).fetchone()[0]==0)
        # A failed receipt must roll back creation of the notice card, allowing a clean retry.
        issue = kb.create_task(c,title="Atomic delivery",assignee="worker",initial_status="blocked")
        c.execute("CREATE TRIGGER inject_receipt_error BEFORE INSERT ON task_events WHEN NEW.kind='workbench_attention_queued' BEGIN SELECT RAISE(ABORT,'simulated receipt write failure'); END")
        try:
            poll()
        except Exception as error:
            assert "simulated receipt write failure" in str(error)
        else:
            raise AssertionError("Expected failure")
        c.execute("DROP TRIGGER inject_receipt_error")
        check("Delivery and receipt roll back together and retry once",
              len(poll()) == 1 and len(receipts(issue))==1 and c.execute("SELECT count(*) FROM tasks WHERE created_by=? AND body LIKE ?",
              (attention.SENDER,"%"+issue+"%")).fetchone()[0]==1)
        target = kb.create_task(c,title="Replacement")
        child = kb.create_task(c,title="Dependent",parents=[superseded])
        def retire(src, dst):
            return client.patch("/tasks/"+src,json={"superseded_by":dst})
        check("Supersession rejects self, missing and dependent targets",
              all(retire(superseded,bad).status_code==400 for bad in (superseded,"unknown",child)))
        api._runtime.require_board_reviews(c)
        plan = api._wb.module("plans")
        with kb.write_txn(c):
            for card_id in (superseded,target):
                plan.enroll(c,card_id,"planner","reviewer")
        check("Retiring an enrolled blocked plan preserves both gates and transfers its dependency",
              retire(superseded,target).status_code==200 and kb.get_task(c,superseded).status=="archived"
              and kb.parent_ids(c,child)==[target] and kb.get_task(c,child).status=="todo"
              and not plan.state(c,superseded)["approved_run"])
        check("Repeated supersession is idempotent and archived history identifies the replacement",
              retire(superseded,target).status_code==200 and retire(superseded,human).status_code==400
              and client.get("/tasks/"+superseded).json()["task"]["superseded_by"]==target
              and c.execute("select count(*) from task_events where task_id=? and kind='workbench_superseded'",(superseded,)).fetchone()[0]==1)
        check("Ordinary archive and completion still require review",
              client.patch("/tasks/"+human,json={"status":"archived"}).status_code>=400
              and client.patch("/tasks/"+human,json={"status":"done"}).status_code>=400)
    print(json.dumps({"checks": checks}))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        main(Path(temp))
