"""Retire a blocked attempt in favour of another card, preserving its audit trail."""
from hermes_cli import kanban_db as kb


def retire(conn, source_id, replacement_id, runtime, plans):
    if source_id == replacement_id:
        raise ValueError("Choose a different replacement card.")
    with kb.write_txn(conn):
        _retire(conn, source_id, replacement_id, runtime, plans)
    kb.recompute_ready(conn)
    return replacement_id


def _retire(conn, source_id, replacement_id, runtime, plans):
    source = kb.get_task(conn, source_id)
    target = kb.get_task(conn, replacement_id)
    if source and source.status == "archived":
        if current(conn, source_id) == replacement_id:
            return replacement_id
        raise ValueError("The card has already been archived.")
    if not source or not target or target.status == "archived" or source.tenant != target.tenant:
        raise ValueError("Choose an existing, unarchived replacement in the same tenant.")
    if source.status != "blocked" or source.current_run_id or source.claim_lock or source.worker_pid:
        raise ValueError("Only an unclaimed blocked attempt can be superseded.")
    if kb._would_cycle(conn, replacement_id, source_id):
        raise ValueError("The replacement depends on this card.")
    children = conn.execute("""SELECT t.id,t.status FROM task_links l JOIN tasks t ON t.id=l.child_id
        WHERE l.parent_id=? AND t.status NOT IN ('done','archived')""", (source_id,)).fetchall()
    if children and plans.state(conn, source_id) and not plans.state(conn, replacement_id):
        raise ValueError("Dependent cards require a replacement plan.")
    for child, status in children:
        if kb._would_cycle(conn, replacement_id, child):
            raise ValueError("Moving dependents to this replacement would create a cycle.")
        if status in ("running","review") and target.status != "done":
            raise ValueError("An active dependent must finish or pause before changing its prerequisite.")
        kb._link(conn, replacement_id, child)
        conn.execute("DELETE FROM task_links WHERE parent_id=? AND child_id=?", (source_id, child))
        if status == "ready" and target.status != "done":
            conn.execute("UPDATE tasks SET status='todo' WHERE id=?", (child,))
        kb._append_event(conn, child, "relinked", {"old_parent":source_id, "parent":replacement_id})
    # Install the revised definitions on boards that already had the older gates.
    for name, install in (("wb_plan_finish",plans.terminal_guard),("wb_guard_terminal",runtime.terminal_guard)):
        definition = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
        if definition and "workbench_superseded" not in definition[0]:
            conn.execute("DROP TRIGGER " + name)
            install(conn)
    kb._append_event(conn, source_id, "workbench_superseded", {"replacement":replacement_id})
    conn.execute("UPDATE tasks SET status='archived' WHERE id=?", (source_id,))
    kb._append_event(conn, source_id, "archived", {"superseded_by":replacement_id})
    kb._append_event(conn, replacement_id, "workbench_replacement", {"supersedes":source_id})


def current(conn, task_id):
    row = conn.execute("""SELECT json_extract(payload,'$.superseded_by') FROM task_events
        WHERE task_id=? AND kind='archived' ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
    return row[0] if row else None
