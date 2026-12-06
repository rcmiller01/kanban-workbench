"""Circuit breaker recovery through the native dispatcher and task lifecycle."""
import json
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch

sys.path.insert(0, str(Path(__file__).resolve().parent / "kanban-workbench"))
from loader import module


@pytest.fixture
def board(tmp_path, monkeypatch):
    db = tmp_path / "isolated.db"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    (tmp_path / "config.yaml").write_text("kanban:\n  orchestrator_profile: orchestrator\n")
    kb.init_db(db)
    with kbc.connect_closing(db) as conn:
        module("attention").track(conn)
        yield db, conn


def trip(conn, task, claim):
    for tripped in (False, True):
        assert claim(conn, task)
        assert dispatch._record_task_failure(conn, task, "Worker preflight failed", outcome="crashed",
                    failure_limit=2, release_claim=True, end_run=True) is tripped


def test_reviewer_recovers_once_then_escalates(board):
    path, conn = board
    attention = module("attention")
    task = kb.create_task(conn, title="Already implemented", assignee="worker")
    assert kb.claim_task(conn, task)
    assert kb.request_review(conn, task, reviewer="reviewer")
    trip(conn, task, kb.claim_review_task)
    with ThreadPoolExecutor(2) as pool:
        notices = [n for batch in pool.map(lambda _: attention.sweep(path), range(2)) for n in batch]
    assert len(notices) == 1
    notice = notices[0]
    run = kb.claim_task(conn, notice).current_run_id
    with pytest.raises(sqlite3.IntegrityError, match="Source breaker is still open"):
        kb.complete_task(conn, notice, summary="Investigated the worker and recorded the outcome.")
    with pytest.raises(ValueError, match="does not own"):
        attention.retry_source(conn, notice, run + 1, "Checked skill")
    with pytest.raises(ValueError, match="preflight"):
        attention.retry_source(conn, notice, run, " ")
    assert attention.retry_source(conn, notice, run, "Required reviewer skill now loads")["status"] == "review"
    recovered = kb.get_task(conn, task)
    assert (recovered.assignee, recovered.consecutive_failures) == ("reviewer", 0)
    assert kb.complete_task(conn, notice, summary="Investigated the worker and recorded the outcome.")
    trip(conn, task, kb.claim_review_task)
    second, = attention.sweep(path)
    assert kb.get_task(conn, second).block_kind == "needs_input"
    assert kb.claim_task(conn, second) is None
    assert not attention.sweep(path) and not attention.sweep(path)
    evidence = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='workbench_human_required'", (task,)).fetchall()
    assert len(evidence) == 1 and json.loads(evidence[0][0])["notice"] == second


def test_preupgrade_closed_notice_and_failed_recovery_worker(board):
    path, conn = board
    attention = module("attention")
    task = kb.create_task(conn, title="Original task", assignee="worker")
    trip(conn, task, kb.claim_task)
    old = kb.create_task(conn, title="Old advisory", assignee="orchestrator", created_by=attention.SENDER)
    assert kb.claim_task(conn, old) and kb.complete_task(conn, old, summary="Someone should retry the source after repair.")
    episode = conn.execute("SELECT max(id) FROM task_events WHERE task_id=? AND kind=?", (task, attention.MARKER)).fetchone()[0]
    kb._append_event(conn, task, attention.RECEIPT, {"lane":"blocked","episode":episode,"notice":old})
    replacement, = attention.sweep(path)
    assert replacement != old and not attention.sweep(path)
    trip(conn, replacement, kb.claim_task)
    assert not attention.sweep(path) and not attention.sweep(path)
    assert kb.get_task(conn, replacement).block_kind == "needs_input"
    assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='workbench_human_required'", (task,)).fetchone()[0] == 1


def test_dispatch_uses_claim_database_and_refuses_unrelated_database(board, monkeypatch):
    db, conn = board
    module("runtime").install_dispatch()
    monkeypatch.setattr(dispatch, "_profile_exists_fn", lambda: lambda _: True)
    task = kb.create_task(conn, title="Resolve the claim", assignee="worker")
    assert kb.kanban_db_path(board="default").resolve() != db
    called = []
    def spawn(card, workspace, board=None):
        called.append((card.id, kb.kanban_db_path(board=board).resolve()))
        return os.getpid()
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db.parent / "unrelated.db"))
    with pytest.raises(ValueError, match="before claiming"):
        dispatch.dispatch_once(conn, board="default", spawn_fn=spawn)
    assert not called and kb.get_task(conn, task).status == "ready"
    assert conn.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 0
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    dispatch.dispatch_once(conn, board="default", spawn_fn=spawn)
    assert called == [(task, db)]


@pytest.mark.parametrize("operator_action", ["hold", "prerequisite"])
def test_stale_recovery_cannot_override_operator_or_parent(board, operator_action):
    path, conn = board
    attention = module("attention")
    task = kb.create_task(conn, title="Await recovery", assignee="worker")
    trip(conn, task, kb.claim_task)
    notice, = attention.sweep(path)
    run = kb.claim_task(conn, notice).current_run_id
    if operator_action == "hold":
        assert kb.block_task(conn, task, kind="needs_input", reason="Paused by operator")
        message = "does not own"
    else:
        parent = kb.create_task(conn, title="Unfinished prerequisite")
        kb._link(conn, parent, task)
        message = "prerequisites"
    with pytest.raises(ValueError, match=message):
        attention.retry_source(conn, notice, run, "Original launch preflight now passes")
    assert kb.get_task(conn, task).status == "blocked"
    assert kb.get_task(conn, task).consecutive_failures == 2


def test_preupgrade_open_notice_is_adopted(board):
    path, conn = board
    attention = module("attention")
    task = kb.create_task(conn, title="Existing breaker", assignee="worker")
    trip(conn, task, kb.claim_task)
    existing = kb.create_task(conn, title="Open advisory", created_by=attention.SENDER, assignee="orchestrator")
    episode = conn.execute("SELECT max(id) FROM task_events WHERE task_id=? AND kind=?", (task, attention.MARKER)).fetchone()[0]
    kb._append_event(conn, task, attention.RECEIPT, {"lane":"blocked","episode":episode,"notice":existing})
    assert not attention.sweep(path) and not attention.sweep(path)
    assert conn.execute("SELECT notice FROM wb_breaker_notices WHERE source=?", (task,)).fetchone()[0] == existing
