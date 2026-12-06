"""Ready and Blocked episodes, including cards created before this fork tracked transitions."""
import json
import re
import time

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_diagnostics as kd
from hermes_cli.config import load_config

MARKER = "workbench_lane_entered"
RECEIPT = "workbench_attention_queued"
SENDER = "kanban-workbench-attention"
LEGACY_READY = {"created", "promoted", "promoted_manual", "unblocked", "changes_requested",
                "reclaimed", "review_reopened", "interrupted", "crashed", "timed_out"}
LEGACY_BLOCKED = {"blocked", "gave_up"}
KINDS = sorted(LEGACY_READY | LEGACY_BLOCKED | {"status", MARKER, RECEIPT})
EVENT_QUERY = ("SELECT id,kind,payload,created_at FROM task_events WHERE task_id=? AND kind IN ("
               + ",".join("?" for _ in KINDS) + ") ORDER BY id DESC")
SUPERSEDED = re.compile(r"(?:^|[.!?]\s+|\n\s*)superseded(?:\s+by\b|[.:]|$)", re.I)


def payload(event):
    raw = kd._task_field(event, "payload") or {}
    return json.loads(raw) if isinstance(raw, str) else raw


def entry(task, newest_first):
    """Use an exact transition when available. Replay native events for older episodes."""
    lane = kd._task_field(task, "status")
    legacy = LEGACY_READY if lane == "ready" else LEGACY_BLOCKED
    fallback = None
    for event in newest_first:
        kind = kd._event_kind(event)
        if kind not in legacy and kind not in ("status", MARKER):
            continue
        info = payload(event)
        target = info.get("status") or info.get("retry_status")
        point = (kd._task_field(event, "id"), kd._event_ts(event))
        if kind == MARKER:
            if target == lane:
                return point
            break
        if fallback is None and (target == lane or (not target and kind in legacy)):
            fallback = point
    return fallback or (0, kd._task_field(task, "created_at"))


def track(conn):
    # SQLite records the lane change even when a stock CLI, worker or dashboard writes it.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='wb_breaker_notice_close'").fetchone():
        return
    with kb.write_txn(conn):
        for action, condition in (("INSERT", ""), ("UPDATE OF status", "AND NEW.status != OLD.status")):
            name = action.split()[0].lower()
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS wb_attention_{name} AFTER {action} ON tasks
                WHEN NEW.status IN ('ready','blocked') {condition}
                BEGIN INSERT INTO task_events(task_id,kind,created_at,payload)
                VALUES (NEW.id,'{MARKER}',CAST(strftime('%s','now') AS INTEGER),json_object('status',NEW.status)); END""")
        conn.execute("""CREATE TABLE IF NOT EXISTS wb_breaker_notices(
            source TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE, trip INTEGER NOT NULL,
            notice TEXT UNIQUE NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            PRIMARY KEY(source,trip))""")
        conn.execute("""CREATE VIEW IF NOT EXISTS wb_open_breakers AS
            SELECT t.id AS source, e.id AS trip, e.payload
            FROM tasks t JOIN task_events e ON e.task_id=t.id AND e.kind='gave_up'
            WHERE t.status='blocked' AND t.current_run_id IS NULL AND e.id=(
                SELECT max(id) FROM task_events WHERE task_id=t.id
                AND kind IN ('gave_up','blocked','unblocked','claimed','status','archived'))""")
        conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_breaker_notice_close BEFORE UPDATE OF status ON tasks
            WHEN NEW.status IN ('done','archived') AND OLD.status NOT IN ('done','archived')
            AND EXISTS (SELECT 1 FROM wb_breaker_notices n JOIN wb_open_breakers b
                ON b.source=n.source AND b.trip=n.trip WHERE n.notice=OLD.id)
            BEGIN SELECT RAISE(ABORT,'Source breaker is still open. Recover or supersede the source, or block this notice for human help.'); END""")


def install_diagnostics():
    # Keep Hermes' native severity, actions and wording. Only replace its source timestamp.
    original = kd._rule_stranded_in_ready
    if original not in kd._RULES:
        return
    def stranded(task, events, runs, now, cfg):
        if kd._task_field(task, "status") != "ready":
            return []
        _, since = entry(task, reversed(events))
        return original(task, [{"kind": "promoted", "created_at": since}], runs, now, cfg)
    kd._RULES[kd._RULES.index(original)] = stranded


def block_context(card, events, episode):
    for event in events:
        if event["id"] < episode:
            break
        if event["kind"] in LEGACY_BLOCKED or event["kind"] == "status":
            info = payload(event)
            reason = str(info.get("reason") or info.get("error") or card["last_failure_error"] or "")
            superseded = bool(info.get("superseded_by") or info.get("kind") == "superseded" or SUPERSEDED.search(reason))
            return reason, superseded
    reason = card["last_failure_error"] or ""
    return reason, bool(SUPERSEDED.search(reason))


def pending(conn, card, now, threshold):
    lane = card["status"]
    events = conn.execute(EVENT_QUERY, (card["id"], *KINDS)).fetchall()
    episode, since = entry(card, events)
    if lane == "ready" and now - since < threshold:
        return None
    if lane == "blocked" and conn.execute("""SELECT 1 FROM wb_open_breakers b
            JOIN wb_breaker_notices n ON n.source=b.source AND n.trip=b.trip
            WHERE b.source=?""", (card["id"],)).fetchone():
        return None
    for event in events:
        if event["id"] < episode:
            break
        if event["kind"] == RECEIPT:
            info = payload(event)
            if info.get("episode") == episode and info.get("lane") == lane:
                # A pre-upgrade notice may already have closed with the source
                # still stuck. Enroll its open successor once, per breaker trip.
                if lane == "blocked" and conn.execute("""SELECT 1 FROM wb_open_breakers b
                        WHERE source=? AND NOT EXISTS (SELECT 1 FROM wb_breaker_notices n
                        WHERE n.source=b.source AND n.trip=b.trip)""",(card["id"],)).fetchone():
                    break
                return None
    reason = ""
    if lane == "blocked":
        reason, superseded = block_context(card, events, episode)
        if superseded:
            return None
    return episode, since, reason


CANDIDATES = """SELECT id,title,status,assignee,created_at,tenant,last_failure_error FROM tasks
    WHERE (status='blocked' OR (status='ready' AND claim_lock IS NULL AND trim(COALESCE(assignee,''))!=''))
    AND COALESCE(created_by,'')!=?"""


def retried_this_phase(conn, source):
    return conn.execute("""SELECT 1 FROM task_events WHERE task_id=? AND kind='workbench_recovery_retry'
        AND id>COALESCE((SELECT max(id) FROM task_events WHERE task_id=?
        AND kind IN ('review_requested','changes_requested')),0)""", (source,source)).fetchone() is not None


def sweep(path, *, board=None, task_id=None):
    config = load_config().get("kanban") or {}
    threshold = float(kd.config_from_kanban_config(config).get("stranded_threshold_seconds", 1800))
    if not 0 < threshold < float("inf"):
        raise ValueError("kanban.diagnostics.stranded_threshold_seconds must be positive and finite")
    recipient = config.get("orchestrator_profile") or "orchestrator"
    notices = []
    with kbc.connect_closing(path) as conn:
        track(conn)
        escalate_blocked_notices(conn, task_id)
        query = CANDIDATES + (" AND id=?" if task_id else "")
        params = (SENDER, task_id) if task_id else (SENDER,)
        for candidate in conn.execute(query, params).fetchall():
            if pending(conn, candidate, int(time.time()), threshold) is None:
                continue
            # A concurrent scan, claim or unblock may have won since the read.
            with kb.write_txn(conn):
                source = candidate["id"]
                card = conn.execute(CANDIDATES + " AND id=?", (SENDER, source)).fetchone()
                now = int(time.time())
                delivery = pending(conn, card, now, threshold) if card else None
                if delivery is None:
                    continue
                episode, since, reason = delivery
                lane = card["status"]
                message = (f"Inspect {source} ({card['title']}). Its assigned profile is "
                           f"{card['assignee'] or 'unassigned'}. ")
                if lane == "blocked":
                    message += f"Block reason: {reason or 'No reason recorded'}."
                else:
                    message += f"It has waited in Ready for {now - since} seconds (threshold {threshold:g})."
                breaker = conn.execute("SELECT trip,payload FROM wb_open_breakers WHERE source=?", (source,)).fetchone()
                exhausted = breaker and retried_this_phase(conn, source)
                if breaker:
                    lane_to_resume = kb._resume_status_from_events(conn, source)
                    message += (f" The circuit breaker tripped. Recovery lane: {lane_to_resume}. Inspect the most recent run and "
                                "verify the cause is corrected. From this notice use kanban_workbench_review action retry_source "
                                "with the preflight evidence in proof. If another card already carries the work, supersede the "
                                "source with that card. If human intervention is required, block this notice with the reason.")
                    prior = conn.execute("""SELECT t.id FROM task_events e JOIN tasks t ON
                        t.id=json_extract(e.payload,'$.notice') WHERE e.task_id=? AND e.id>? AND e.kind=?
                        AND t.created_by=? AND t.status NOT IN ('done','archived') ORDER BY e.id DESC LIMIT 1""",
                        (source, breaker["trip"], RECEIPT, SENDER)).fetchone()
                    if prior:
                        conn.execute("INSERT INTO wb_breaker_notices VALUES(?,?,?)",(source,breaker["trip"],prior[0]))
                        kb.add_comment(conn,prior[0],SENDER,message)
                        continue
                else:
                    message += " Check its current state and history before deciding whether to route, replan or close this notice."
                if exhausted:
                    message = (f"Human help required for {source} ({card['title']}). Recovery already retried the "
                               f"{lane_to_resume} phase and the breaker tripped again. Latest failure: {reason}")
                notice = kb.create_task(conn, title=f"Attention: {card['title']} ({lane})", body=message,
                                        created_by=SENDER, assignee=recipient, tenant=card["tenant"],
                                        workspace_kind="scratch", completion_contract="local-only", board=board,
                                        **({"initial_status":"blocked"} if exhausted else {}))
                kb._append_event(conn, source, RECEIPT, {"notice": notice, "recipient": recipient,
                                 "lane": lane, "episode": episode, "since": since})
                if breaker:
                    conn.execute("INSERT INTO wb_breaker_notices VALUES(?,?,?)",(source,breaker["trip"],notice))
                if exhausted:
                    conn.execute("UPDATE tasks SET block_kind='needs_input',block_recurrences=1 WHERE id=?", (notice,))
                    kb._append_event(conn, notice, "blocked", {"kind":"needs_input","reason":message})
                    event = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                    kb._append_event(conn, source, "workbench_human_required",
                                     {"notice":notice,"notice_event":event,"reason":message})
                    kb.add_comment(conn, source, SENDER, f"{message} Recovery card: {notice}.")
                notices.append(notice)
    return notices


def escalate_blocked_notices(conn, task_id):
    """Put a failed or manually blocked recovery in the human queue without spawning another notice."""
    query = """SELECT n.source,n.notice,t.block_kind,t.last_failure_error,
        (SELECT max(id) FROM task_events WHERE task_id=t.id AND kind IN ('blocked','gave_up')) AS event
        FROM wb_breaker_notices n JOIN wb_open_breakers b ON b.source=n.source AND b.trip=n.trip
        JOIN tasks t ON t.id=n.notice WHERE t.status='blocked'"""
    if task_id:
        query += " AND (n.notice=? OR n.source=?)"
    args = (task_id, task_id) if task_id else ()
    rows = conn.execute(query, args).fetchall()
    for row in rows:
        with kb.write_txn(conn):
            current = conn.execute(query + " AND n.notice=?", (*args, row["notice"])).fetchone()
            if not current or not current["event"]:
                continue
            source, notice = current["source"], current["notice"]
            if conn.execute("""SELECT 1 FROM task_events WHERE task_id=? AND kind='workbench_human_required'
                    AND json_extract(payload,'$.notice_event')=?""", (source, current["event"])).fetchone():
                continue
            record = conn.execute("SELECT payload FROM task_events WHERE id=?", (current["event"],)).fetchone()
            detail = payload(record)
            reason = detail.get("reason") or detail.get("error") or current["last_failure_error"] or "Recovery is blocked"
            if not current["block_kind"]:
                # Native classification of a tripped notice, in the same transaction as its escalation.
                conn.execute("""UPDATE tasks SET block_kind='needs_input', block_recurrences=1
                    WHERE id=? AND block_kind IS NULL AND current_run_id IS NULL""", (notice,))
                kb._append_event(conn, notice, "blocked",
                                 {"kind":"needs_input","reason":reason,"classified_in_place":True})
            marker = conn.execute("SELECT max(id) FROM task_events WHERE task_id=? AND kind IN ('blocked','gave_up')",
                                  (notice,)).fetchone()[0]
            kb._append_event(conn, source, "workbench_human_required",
                             {"notice":notice,"notice_event":marker,"reason":reason})
            kb.add_comment(conn, source, SENDER, f"Human help required on recovery card {notice}. {reason}")


def retry_source(conn, notice, run, proof):
    """Resume only this owned notice's breaker episode; spend one recovery per delivery phase."""
    if not isinstance(proof, str) or not 0 < len(proof.strip()) <= 16000:
        raise ValueError("Record the correction and its observed preflight result in proof.")
    recipient = (load_config().get("kanban") or {}).get("orchestrator_profile") or "orchestrator"
    with kb.write_txn(conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='wb_breaker_notices'").fetchone():
            raise ValueError("This board has no recorded recovery notices.")
        incident = conn.execute("""SELECT n.source,n.trip FROM wb_breaker_notices n
            JOIN wb_open_breakers b ON b.source=n.source AND b.trip=n.trip
            JOIN tasks t ON t.id=n.notice JOIN task_runs r ON r.id=t.current_run_id AND r.task_id=t.id
            WHERE t.id=? AND t.created_by=? AND t.assignee=? AND t.status='running'
            AND r.id=? AND r.profile=t.assignee AND r.ended_at IS NULL""",(notice,SENDER,recipient,run)).fetchone()
        if not incident:
            raise ValueError("This run does not own an outstanding breaker notice for the source.")
        source, trip = incident
        if retried_this_phase(conn, source):
            raise ValueError("Recovery already retried this phase. Block this notice for human help with the latest error.")
        lane = kb._resume_status_from_events(conn,source)
        if kb._landing_status_after_parents(conn,source) != "ready":
            raise ValueError("The source still has open prerequisites. Resolve them before retrying.")
        landing = lane
        # Same reset as native unblock, under the incident and ownership lock.
        if conn.execute("""UPDATE tasks SET status=?,consecutive_failures=0,last_failure_error=NULL
            WHERE id=? AND status='blocked' AND current_run_id IS NULL AND claim_lock IS NULL
            AND worker_pid IS NULL""",(landing,source)).rowcount != 1:
            raise ValueError("The source has a live claim or has already moved.")
        result = {"source":source,"notice":notice,"trip":trip,"resume_status":lane,"status":landing,"proof":proof.strip()}
        kb._append_event(conn,source,"unblocked",{"status":landing,"resume_status":lane})
        kb._append_event(conn,source,"workbench_recovery_retry",result)
        kb._append_event(conn,notice,"workbench_source_resumed",result,run_id=run)
        return result


def on_blocked(task_id, board=None, **kwargs):
    path = kb.kanban_db_path(board=board)
    if path.is_file():
        sweep(path, board=board, task_id=task_id)
