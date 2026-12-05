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
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='wb_attention_update'").fetchone():
        return
    with kb.write_txn(conn):
        for action, condition in (("INSERT", ""), ("UPDATE OF status", "AND NEW.status != OLD.status")):
            name = action.split()[0].lower()
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS wb_attention_{name} AFTER {action} ON tasks
                WHEN NEW.status IN ('ready','blocked') {condition}
                BEGIN INSERT INTO task_events(task_id,kind,created_at,payload)
                VALUES (NEW.id,'{MARKER}',CAST(strftime('%s','now') AS INTEGER),json_object('status',NEW.status)); END""")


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
    for event in events:
        if event["id"] < episode:
            break
        if event["kind"] == RECEIPT:
            info = payload(event)
            if info.get("episode") == episode and info.get("lane") == lane:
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


def sweep(path, *, board=None, task_id=None):
    config = load_config().get("kanban") or {}
    threshold = float(kd.config_from_kanban_config(config).get("stranded_threshold_seconds", 1800))
    if not 0 < threshold < float("inf"):
        raise ValueError("kanban.diagnostics.stranded_threshold_seconds must be positive and finite")
    recipient = config.get("orchestrator_profile") or "orchestrator"
    notices = []
    with kbc.connect_closing(path) as conn:
        track(conn)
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
                message += " Check its current state and history before deciding whether to route, replan or close this notice."
                notice = kb.create_task(conn, title=f"Attention: {card['title']} ({lane})", body=message,
                                        created_by=SENDER, assignee=recipient, tenant=card["tenant"],
                                        workspace_kind="scratch", completion_contract="local-only", board=board)
                kb._append_event(conn, source, RECEIPT, {"notice": notice, "recipient": recipient,
                                 "lane": lane, "episode": episode, "since": since})
                notices.append(notice)
    return notices


def on_blocked(task_id, board=None, **kwargs):
    path = kb.kanban_db_path(board=board)
    if path.is_file():
        sweep(path, board=board, task_id=task_id)
