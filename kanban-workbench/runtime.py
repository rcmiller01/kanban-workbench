"""Adapters for the native Hermes operations that precede its public observers."""
from dataclasses import dataclass
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from threading import RLock
import time
import re
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc

from hermes_cli import kanban_db_dispatch as dispatch, kanban_pr_acceptance_store as acceptance

_lock = RLock()
_dry_dispatch = ContextVar("workbench_dispatch_dry_run",default=False)


def install_notices():
    from gateway.kanban_watchers_notifier import _KanbanNotification
    with _lock:
        original=_KanbanNotification.format_event
        if getattr(original,"_workbench",False): return
        send_pings=_KanbanNotification._send_pings
        passive=ContextVar("workbench_passive_delivery",default=None)
        delivered={}

        @wraps(send_pings)
        async def send(notice):
            pending={}
            marker=passive.set(pending)
            try:
                ok=await send_pings(notice)
            finally:
                passive.reset(marker)
            if ok:
                now=time.monotonic()
                with _lock:
                    for key in list(delivered):
                        if delivered[key]<now or len(delivered)>2048:
                            delivered.pop(key)
                    delivered.update(pending)
            return ok

        @wraps(original)
        def format_event(notice,event):
            if event.kind!="crashed":
                return original(notice,event)
            events=notice.d["events"]
            key=lambda e:(e.task_id,e.kind,(e.payload or {}).get("exit_kind"),(e.payload or {}).get("exit_code"))
            index=next((i for i,e in enumerate(events) if e.id==event.id),None)
            if index is None: return original(notice,event)
            if index+1<len(events) and key(events[index+1])==key(event):
                return None
            count=1
            while index>=count and key(events[index-count])==key(event):
                count+=1
            text=original(notice,event)
            pending=passive.get()
            if text and pending is not None and notice.send_passive and notice.is_push_adapter:
                route=(notice.board_slug,notice.sub_profile,notice.sub_key,key(event))
                now=time.monotonic()
                with _lock:
                    if delivered.get(route,0)>now:
                        return None
                pending[route]=now+300
            return f"{text} ({count} consecutive crashes)" if count>1 and text else text

        format_event._workbench=True
        _KanbanNotification.format_event=format_event
        _KanbanNotification._send_pings=send


def install_respawn(active_pr,forges=None):
    """Port Dev's terminal lift onto the split guard in the newer dispatcher."""
    from hermes_cli import kanban_db_respawn_guard as guard
    with _lock:
        native = guard.check_respawn_guard
        if getattr(native,"_workbench",False):
            return
        dispatch_lane = dispatch._dispatch_lane_task
        sources=forges.respawn_sources() if forges else {}
        pattern=None
        if sources:
            pattern=re.compile(r"(?<![\w/])("+ "|".join(re.escape(s) for s in sources)+r")(\d{1,12})(?![\w/])")
            original_pattern=guard._RESPAWN_GUARD_PR_URL_RE
            class LinkedPR:
                def search(self,body):
                    return original_pattern.search(body) or pattern.search(body)
            guard._RESPAWN_GUARD_PR_URL_RE=LinkedPR()

        def comments(conn, task, now):
            rows = guard._rows_since(conn,"task_comments",task,now-guard._RESPAWN_GUARD_PR_WINDOW,
                                     cols=", body",unreadable=now)
            found=[]
            for stamp,row in rows:
                body=kb._lossy_text(row["body"]) or ""
                if active_pr.PR_URL_RE.search(body) or (pattern and pattern.search(body)):
                    found.append((stamp,body))
            return sorted(found)

        @wraps(native)
        def check(conn, task_id, *, lane="ready", dry_run=None):
            reason=native(conn, task_id, lane=lane)
            if reason!="active_pr":
                return reason
            now=int(time.time())
            linked=comments(conn,task_id,now)
            if not linked:
                return reason
            github=[body for _,body in linked if active_pr.PR_URL_RE.search(body)]
            terminal=active_pr.terminal_states(github) if github else []
            if terminal is None: return reason
            if pattern:
                for prefix,num in sorted({pair for _,body in linked for pair in pattern.findall(body)}):
                    url=prefix+num
                    state=active_pr._cached_pr_state(url,url,reader=lambda _,p=prefix,n=int(num):forges.respawn_state(sources[p],n))
                    if state not in ("MERGED","CLOSED"): return reason
                    terminal.append((prefix.removesuffix("/pulls/"),int(num),state))
            if not terminal: return reason
            # The forge read can take seconds. Honor a concurrent high-priority
            # hold or handoff, and never release against a changed comment set.
            reason=native(conn,task_id,lane=lane)
            if reason!="active_pr" or comments(conn,task_id,now)!=linked:
                return reason
            active_pr.record_lift(conn,task_id,terminal,generation=max(stamp for stamp,_ in linked),
                                  dry_run=_dry_dispatch.get() if dry_run is None else dry_run)
            return None

        @wraps(dispatch_lane)
        def lane_with_mode(*args, **kwargs):
            token=_dry_dispatch.set(kwargs["dry_run"])
            try:
                return dispatch_lane(*args,**kwargs)
            finally:
                _dry_dispatch.reset(token)

        check._workbench=True
        dispatch._dispatch_lane_task=lane_with_mode
        guard.check_respawn_guard=check
        dispatch.check_respawn_guard=check


def install_dispatch():
    with _lock:
        if getattr(dispatch._reclaim_dead_workers, "_workbench", False):
            return
        classify = dispatch._classify_dead_worker
        reclaim = dispatch._reclaim_dead_workers
        release_stale = kb.release_stale_claims
        tick = dispatch.dispatch_once

        @wraps(tick)
        def dispatch_bound(conn, **kwargs):
            # The native launcher computes the child's DB from the board slug
            # again. Resolve it against the same physical DB used to claim.
            board = kwargs.get("board")
            database = kbc._main_db_file(conn)
            if not database:
                if kwargs.get("dry_run"):
                    return tick(conn, **kwargs)
                raise ValueError("Dispatch requires a file-backed Kanban board for worker admission.")
            actual = Path(database).resolve()
            if kb.kanban_db_path(board=board).resolve() == actual:
                return tick(conn, **kwargs)
            with kb.pin_first_board_resolution():
                resolved = kb.kanban_db_path(board=board).resolve()
                if resolved != actual:
                    raise ValueError(f"Dispatch stopped before claiming: worker board {resolved} differs from open board {actual}.")
                return tick(conn, **kwargs)

        dispatch.dispatch_once = dispatch_bound

        class Interrupted(dispatch._DeadWorker):
            @property
            def run_outcome(self):
                return "interrupted"

        @wraps(classify)
        def classify_exit(pid, claimer, exit_code=None, **kwargs):
            result = classify(pid, claimer, exit_code, **kwargs)
            # An old per-task exit trailer can survive into an unrelated run.
            # Only an owner receipt bound to this claim or an actual reaped
            # process status is grounds to waive a failure.
            if (result.kind,result.code)==("nonzero_exit",130) and (
                    exit_code is not None or dispatch._classify_worker_exit(pid)==("nonzero_exit",130)):
                result = Interrupted("interrupted", 130, "Worker interrupted (exit 130); retry available.",
                                     "interrupted", {**result.event_payload, "exit_kind":"interrupted"})
            return result

        @wraps(reclaim)
        def reclaim_workers(*args, **kwargs):
            # Hermes owns the PID/claim CAS, phase restoration, run closure and exit
            # observer. Separate only the interrupted runs before breaker accounting.
            sweep = reclaim(*args, **kwargs)
            interrupted = {tid for tid, _, _, dead in sweep.crash_details if isinstance(dead, Interrupted)}
            if interrupted:
                sweep.crashed[:] = [tid for tid in sweep.crashed if tid not in interrupted]
                sweep.crash_details[:] = [entry for entry in sweep.crash_details if entry[0] not in interrupted]
            return sweep

        reclaim_workers._workbench = True
        dispatch._classify_dead_worker = classify_exit
        dispatch._reclaim_dead_workers = reclaim_workers
        @wraps(release_stale)
        def release_expired(conn, **kwargs):
            # Hermes checks lease expiry ahead of its dead-PID sweep. A long
            # gateway restart must still honor the exact run's exit receipt.
            from hermes_cli.kanban_owner_recovery import managed_run_exit_code, owner_reclaim_blocked
            now = int(time.time())
            rows = conn.execute("""SELECT id, current_run_id, claim_lock, worker_pid, worker_started_at,assignee
                FROM tasks WHERE status='running' AND claim_expires<? AND worker_pid IS NOT NULL""",(now,)).fetchall()
            count = 0
            for row in rows:
                pid, lock, task = row["worker_pid"], row["claim_lock"], row["id"]
                if not (lock or "").startswith(kb._host_prefix()) or dispatch._worker_alive(pid,row["worker_started_at"]):
                    continue
                with kb.write_txn(conn):
                    code=managed_run_exit_code(conn,task,pid,lock)
                    if code is None:
                        kind,code=dispatch._classify_worker_exit(pid)
                        if kind!="nonzero_exit": continue
                    if code!=130 or owner_reclaim_blocked(conn,task,crash_sweep=True):
                        continue
                    run=row["current_run_id"]
                    lane=kb._retry_status_for_run(conn,task,run)
                    changed=conn.execute("""UPDATE tasks SET status=?,claim_lock=NULL,claim_expires=NULL,
                        worker_pid=NULL,worker_started_at=NULL WHERE id=? AND status='running' AND current_run_id=?
                        AND claim_lock=? AND worker_pid=? AND claim_expires<?""",(lane,task,run,lock,pid,now))
                    if not changed.rowcount: continue
                    payload={"pid":pid,"claimer":lock,"exit_code":130,"exit_kind":"interrupted","retry_status":lane}
                    kb._end_run(conn,task,outcome="interrupted",status="interrupted",
                                error="Worker interrupted (exit 130); retry available.", metadata=payload)
                    kb._append_event(conn,task,"interrupted",payload,run_id=run)
                count+=1
                if kb._kanban_observer_consumed("on_kanban_worker_exited"):
                    kb._fire_kanban_lifecycle_hook("on_kanban_worker_exited",task,board=kb.get_current_board(),
                        assignee=row["assignee"],run_id=run,worker_pid=pid,exit_kind="interrupted",
                        exit_code=130,outcome="interrupted",retry_status=lane)
            return count+release_stale(conn,**kwargs)
        kb.release_stale_claims=release_expired


def terminal_guard(conn):
    conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_guard_terminal BEFORE UPDATE OF status ON tasks
        WHEN NEW.status IN ('done','archived') AND OLD.status != NEW.status
        AND NOT (OLD.status='done' AND NEW.status='archived')
        AND NOT (OLD.status='blocked' AND NEW.status='archived' AND EXISTS (
            SELECT 1 FROM task_events e JOIN tasks t ON t.id=json_extract(e.payload,'$.replacement')
            WHERE e.task_id=OLD.id AND e.kind='workbench_superseded' AND t.id!=OLD.id AND t.status!='archived'
            AND e.id=(SELECT MAX(id) FROM task_events WHERE task_id=OLD.id)))
        AND (EXISTS (SELECT 1 FROM wb_review_policy)
             OR EXISTS (SELECT 1 FROM task_events WHERE task_id=OLD.id
                        AND kind IN ('workbench_repository','workbench_handoff')))
        AND NOT EXISTS (SELECT 1 FROM wb_review_grant WHERE task=OLD.id)
        BEGIN SELECT RAISE(ABORT,'Workbench review required. Complete through a review-enabled Hermes process.'); END""")


def enroll(conn):
    """Install within the transaction which first binds the card to its review."""
    if not conn.in_transaction:
        raise RuntimeError("Review enrollment requires the card transaction.")
    conn.execute("CREATE TABLE IF NOT EXISTS wb_review_policy (singleton INTEGER PRIMARY KEY CHECK(singleton=1))")
    conn.execute("CREATE TABLE IF NOT EXISTS wb_no_committed_grants (id INTEGER PRIMARY KEY CHECK(id<0))")
    # A grant references a deliberately nonexistent positive key. It must be
    # consumed by the status UPDATE before the verifier's transaction can commit.
    conn.execute("""CREATE TABLE IF NOT EXISTS wb_review_grant (
        task TEXT PRIMARY KEY, guard INTEGER NOT NULL CHECK(guard=1)
        REFERENCES wb_no_committed_grants(id) DEFERRABLE INITIALLY DEFERRED)""")
    terminal_guard(conn)
    conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_consume_review AFTER UPDATE OF status ON tasks
        WHEN NEW.status='done' AND OLD.status!='done'
        BEGIN DELETE FROM wb_review_grant WHERE task=OLD.id; END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_public_submission BEFORE UPDATE OF status ON tasks
        WHEN NEW.status='review' AND OLD.status!='review' AND EXISTS(
            SELECT 1 FROM task_events WHERE task_id=OLD.id AND kind='workbench_repository'
            AND json_array_length(payload,'$.public_checks')>0)
        AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.task_id=OLD.id AND e.kind='workbench_handoff'
            AND json_type(e.payload,'$.public')='object' AND e.id>COALESCE((SELECT MAX(id) FROM task_events
                WHERE task_id=OLD.id AND kind IN ('changes_requested','workbench_public_failure')),0)
            AND (OLD.status!='running' OR json_extract(e.payload,'$.submitted_run')=OLD.current_run_id
                 OR EXISTS(SELECT 1 FROM task_events WHERE task_id=OLD.id AND run_id=OLD.current_run_id
                    AND kind='claimed' AND json_extract(payload,'$.source_status')='review')))
        BEGIN SELECT RAISE(ABORT,'Run the registered public checks at handoff before requesting review.'); END""")


def policy_version(conn, task):
    """Event ids bind the pass to the latest handoff and registry entry."""
    return tuple(conn.execute("""SELECT MAX(CASE WHEN kind='workbench_repository' THEN id END),
        MAX(CASE WHEN kind='workbench_handoff' THEN id END),
        MAX(CASE WHEN kind='workbench_review_pass' THEN id END),
        MAX(CASE WHEN kind='changes_requested' THEN id END)
        FROM task_events WHERE task_id=? AND kind IN
        ('workbench_repository','workbench_handoff','workbench_review_pass','changes_requested')""",(task,)).fetchone())


def board_requires_review(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_review_policy'").fetchone()
                and conn.execute("SELECT 1 FROM wb_review_policy").fetchone())


def require_board_reviews(conn):
    with kb.write_txn(conn):
        enroll(conn)
        conn.execute("INSERT OR IGNORE INTO wb_review_policy VALUES(1)")


def enable_retry_floor(conn):
    """Raise explicit limits on unfinished cards. Keep native defaults and larger limits."""
    with kb.write_txn(conn):
        for name, event in (("insert","INSERT"),("edit","UPDATE OF max_retries,status")):
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS wb_retry_floor_{name} AFTER {event} ON tasks
                WHEN NEW.max_retries<2 AND NEW.status NOT IN ('done','archived')
                BEGIN UPDATE tasks SET max_retries=2 WHERE id=NEW.id; END""")
        return conn.execute("""UPDATE tasks SET max_retries=2
            WHERE max_retries<2 AND status NOT IN ('done','archived')""").rowcount


def upgrade_board(path):
    with kbc.connect_closing(path) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='wb_guard_terminal'").fetchone():
            return
        if conn.execute("SELECT 1 FROM task_events WHERE kind IN ('workbench_repository','workbench_handoff') LIMIT 1").fetchone():
            with kb.write_txn(conn):
                enroll(conn)


@dataclass
class Approved:
    native: object
    ownership: tuple
    policy: tuple


def install_review(reviews, forges):
    with _lock:
        if getattr(acceptance.prepare_acceptance, "_workbench", False):
            return
        prepare = acceptance.prepare_acceptance
        record = acceptance.record_acceptance

        @wraps(prepare)
        def prepare_review(conn, task, expected_run_id, metadata):
            _,binding=reviews.latest(conn,task,"workbench_repository")
            if binding.get("github"):
                _,handoff=reviews.latest(conn,task,"workbench_handoff")
                number=handoff.get("number") or binding.get("number")
                if not number:
                    raise ValueError("Record the GitHub PR handoff first.")
                url=f"https://github.com/{binding['github']}/pull/{number}"
                if (metadata or {}).get("published_pr",url)!=url:
                    raise ValueError("Complete the exact PR assigned for review.")
                metadata={**(metadata or {}),"published_pr":url}
            native = prepare(conn, task, expected_run_id, metadata)
            policy = policy_version(conn, task)
            if reviews.latest(conn,task,"workbench_plan_created")[0]:
                row=conn.execute("SELECT approved_run FROM wb_plan WHERE task=?", (task,)).fetchone()
                if not expected_run_id or not row or row[0] != expected_run_id:
                    raise ValueError("Use approve_plan on the current revision before completing this plan.")
                if native is False:
                    return False
                # The plan trigger checks the revision's text and owning reviewer at the
                # terminal UPDATE. A board-wide review policy also needs the usual grant.
                return Approved(native, acceptance._snapshot(conn,task), policy)
            if native is False or (not any(policy[:3]) and not board_requires_review(conn)):
                return native
            ownership = acceptance._snapshot(conn, task)
            if ownership is None or ownership[1] not in ("running","ready","blocked","review"):
                return False
            if expected_run_id is not None and ownership[0] != expected_run_id:
                return False
            try:
                reviews.verify(conn, task, reviews.inspector(conn,task,forges), rerun=True)
            except reviews.PublicRegression as exc:
                if expected_run_id and ownership[1]=="running" and kb._retry_status_for_run(conn,task,expected_run_id)=="review":
                    kb.request_changes(conn,task,expected_run_id=expected_run_id,reason=str(exc))
                raise
            return Approved(native, ownership, policy)

        @wraps(record)
        def record_review(conn, task, approved):
            if not isinstance(approved, Approved):
                return record(conn, task, approved)
            if approved.ownership != acceptance._snapshot(conn, task) or approved.policy != policy_version(conn, task):
                return False
            if approved.native is not None and not record(conn, task, approved.native):
                return False
            if not conn.in_transaction or not conn.execute("PRAGMA foreign_keys").fetchone()[0]:
                raise ValueError("Completing a reviewed card requires the native transaction and foreign-key checks.")
            enroll(conn)  # also upgrades pre-0.2 managed cards on first verified close
            conn.execute("INSERT INTO wb_review_grant(task,guard) VALUES(?,1)",(task,))
            return True

        prepare_review._workbench = True
        acceptance.record_acceptance = record_review
        acceptance.prepare_acceptance = prepare_review
