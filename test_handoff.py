"""Exercise native review tools and dispatch against a disposable Hermes board."""
from pathlib import Path
import json
import os
import subprocess
import sys
from unittest.mock import patch

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch
from hermes_constants import get_default_hermes_root
from tools import kanban_tools as worker

sys.path.insert(0, str(Path(__file__).resolve().parent / "kanban-workbench"))
from loader import module
import loader


def bound_docs(conn, repo):
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Fixture",
                                        "-c", "user.email=fixture@localhost", *args], text=True).strip()
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "Base")
    git("switch", "-q", "-c", "docs")
    (repo / "README.md").write_text("Open the guide.\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-qm", "Add guide")
    head = git("rev-parse", "HEAD")
    task = kb.create_task(conn, title="Review the guide", body="Confirm the README tells the reader to open the guide.",
                          assignee="qwen-worker-1")
    with kb.write_txn(conn):
        module("runtime").enroll(conn)
        kb._append_event(conn, task, "workbench_repository", {"target":"fixture-docs", "branch":"docs", "public_checks":[]})
    inventory = {"fixture-docs":{"kind":"git", "path":str(repo), "base":"main"}}
    # Register only inside this fixture's dedicated Hermes home.
    assert Path(get_default_hermes_root()).resolve() == repo.parent.resolve()
    registry = repo.parent / "plugin-data/kanban-workbench/repositories.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    with registry.open("x", encoding="utf-8") as stream:
        json.dump(inventory, stream)
    run = kb.claim_task(conn, task).current_run_id
    with patch.dict(os.environ, {
        "HERMES_KANBAN_TASK":task, "HERMES_KANBAN_RUN_ID":str(run)
    }):
        result = json.loads(worker._handle_request_review({"task_id":task, "reviewer":"reviewer", "summary":"Check the guide."}))
    assert not result.get("error"), result
    card = kb.get_task(conn, task)
    assert (card.status, card.assignee) == ("review", "reviewer")
    _, receipt = module("reviews").latest(conn, task, "workbench_handoff")
    assert receipt["revision"]["head"] == head
    assert receipt["submitted_run"] == run and receipt["reviewer"] == "reviewer"
    assert "public" not in receipt
    assert not module("reviews").latest(conn, task, "workbench_review_pass")[0]
    return task, receipt["revision"]["head"]


def legacy_docs(conn):
    task = kb.create_task(conn, title="Docs with prose checks under the legacy gate",
                          body="Verify that the guide links to the index.", assignee="qwen-worker-1")
    def unexpected_spawn(*args, **kwargs):
        raise AssertionError("A worker was launched for a card that should have been parked")
    with patch.object(dispatch, "_profile_exists_fn", return_value=lambda _: True):
        tick = dispatch.dispatch_once(conn, spawn_fn=unexpected_spawn, max_spawn=2)
    assert kb.get_task(conn, task).status == "blocked", tick
    assert kb.claim_task(conn, task) is None
    assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?", (task,)).fetchone()[0] == 0
    _, notice = module("reviews").latest(conn, task, "workbench_attention_queued")
    card = kb.get_task(conn, notice["notice"])
    assert card.assignee == "orchestrator" and "hermes-check" in card.body
    assert conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='workbench_attention_queued'",
                        (task,)).fetchone()[0] == 1
    deliveries = []
    def record_delivery(claimed, workspace, board=None):
        deliveries.append((claimed.id, claimed.assignee))
    with patch.object(dispatch, "_profile_exists_fn", return_value=lambda _: True):
        dispatch.dispatch_once(conn, spawn_fn=record_delivery, max_spawn=2)
    assert deliveries == [(card.id, "orchestrator")]
    assert kb.get_task(conn, task).status == "blocked"
    return task, card.id


def test_docs_routes(tmp_path, monkeypatch):
    db = tmp_path / "kanban.db"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    profile = tmp_path / "profiles/reviewer"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("{}\n", encoding="utf-8")
    kb.init_db(db)
    module("handoff").install(loader)
    with kbc.connect_closing(db) as conn:
        task, _ = bound_docs(conn, tmp_path / "repo")
        assert kb.claim_review_task(conn, task).current_run_id
        conn.executescript("""
            CREATE TABLE local_gate_cards(task TEXT PRIMARY KEY, body TEXT);
            CREATE TRIGGER enroll_legacy AFTER INSERT ON tasks WHEN NEW.assignee='qwen-worker-1'
            BEGIN INSERT INTO local_gate_cards VALUES(NEW.id,NEW.body); END;
            CREATE TRIGGER local_gate_guard BEFORE UPDATE OF status ON tasks
            WHEN NEW.status='review' AND EXISTS(SELECT 1 FROM local_gate_cards WHERE task=NEW.id)
            BEGIN SELECT RAISE(ABORT,'Legacy permit required'); END;
        """)
        legacy_docs(conn)


def test_required_repository_checks_block_prose_before_claim(tmp_path, monkeypatch):
    db = tmp_path / "kanban.db"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    kb.init_db(db)
    module("handoff").install(loader)
    checks = [{"name":"links", "image":"sha256:" + "1" * 64, "argv":["check-links"]}]
    with kbc.connect_closing(db) as conn:
        task = kb.create_task(conn, title="Check guide links", body="Confirm links resolve.", assignee="qwen-worker-1")
        with kb.write_txn(conn):
            kb._append_event(conn, task, "workbench_repository", {"target":"docs", "public_checks":checks})
        with patch.object(module("forges"), "targets", return_value={"docs":{"require_public_cases":True, "public_checks":checks}}):
            assert kb.claim_task(conn, task) is None
        assert kb.get_task(conn, task).status == "blocked"
        _, notice = module("reviews").latest(conn, task, "workbench_attention_queued")
        assert "workbench-cases" in kb.get_task(conn, notice["notice"]).body
        assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?", (task,)).fetchone()[0] == 0
