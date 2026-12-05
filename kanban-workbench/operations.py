"""Board-local operations. Timers and their admission checks are opt-in per card."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import time
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc

def _policy_tables(c):
    c.execute("""CREATE TABLE IF NOT EXISTS wb_fixes(task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
               repo TEXT NOT NULL,fix TEXT NOT NULL,branch TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS wb_checkout_owners(task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
        checkout TEXT NOT NULL)""")

def check_duplicate(c,params,key):
    _policy_tables(c)
    contract=params["completion_contract"]
    repo=contract.removeprefix("https://github.com/").split("/pull/")[0].casefold()
    branch=params["branch_name"].strip()
    if branch in ("main","master"): raise ValueError("Use a dedicated PR branch.")
    dup=c.execute("""SELECT f.task FROM wb_fixes f JOIN tasks t ON t.id=f.task
      WHERE f.repo=? AND (f.fix=? OR f.branch=?) AND t.status NOT IN ('done','archived') LIMIT 1""",
      (repo,key.strip().casefold(),branch)).fetchone()
    if dup: raise ValueError("Existing active work on this fix or branch: "+dup[0])
    other=c.execute("SELECT id FROM tasks WHERE completion_contract=? AND branch_name=? AND status NOT IN ('done','archived')",
                    (contract,branch)).fetchone()
    if other: raise ValueError("Branch already assigned to "+other[0])
    if params.get("checkout_id"):
        owner=c.execute("""SELECT f.task FROM wb_fixes f JOIN tasks t ON t.id=f.task LEFT JOIN wb_checkout_owners w ON w.task=f.task
            WHERE (w.checkout=? OR (w.task IS NULL AND t.workspace_path=?)) AND (f.branch=? OR f.fix=?)
            AND t.status NOT IN ('archived','done') LIMIT 1""",
            (params["checkout_id"],params["workspace_path"],branch,key.strip().casefold())).fetchone()
        if owner: raise ValueError("This checkout already has active work on the branch or fix: "+owner[0])

def register_fix(c,tid,params,key):
    _policy_tables(c)
    repo=params["completion_contract"].removeprefix("https://github.com/").split("/pull/")[0].casefold()
    c.execute("INSERT OR IGNORE INTO wb_fixes(task,repo,fix,branch) VALUES(?,?,?,?)",
              (tid,repo,key.strip().casefold(),params["branch_name"].strip()))
    if params.get("checkout_id"):
        c.execute("INSERT OR IGNORE INTO wb_checkout_owners VALUES(?,?)",(tid,params["checkout_id"]))
    c.execute("""CREATE TRIGGER IF NOT EXISTS wb_workspace_identity BEFORE UPDATE OF branch_name,workspace_kind,workspace_path ON tasks
        WHEN EXISTS(SELECT 1 FROM wb_fixes WHERE task=OLD.id) AND
        (NEW.branch_name IS NOT OLD.branch_name OR NEW.workspace_kind IS NOT OLD.workspace_kind OR NEW.workspace_path IS NOT OLD.workspace_path)
        BEGIN SELECT RAISE(ABORT,'A registered card must keep its own worktree and branch.'); END""")
    c.execute("""CREATE TRIGGER IF NOT EXISTS wb_reopen_owned_fix BEFORE UPDATE OF status ON tasks
        WHEN OLD.status IN ('done','archived') AND NEW.status NOT IN ('done','archived') AND EXISTS (
            SELECT 1 FROM wb_fixes a JOIN wb_fixes b ON a.repo=b.repo AND (a.fix=b.fix OR a.branch=b.branch)
            JOIN tasks other ON other.id=b.task WHERE a.task=NEW.id AND b.task!=NEW.id AND other.status NOT IN ('done','archived'))
        BEGIN SELECT RAISE(ABORT,'Another active card owns this fix or branch.'); END""")
    c.execute("""CREATE TRIGGER IF NOT EXISTS wb_reopen_checkout BEFORE UPDATE OF status ON tasks
        WHEN OLD.status IN ('done','archived') AND NEW.status NOT IN ('done','archived') AND EXISTS (
            SELECT 1 FROM wb_checkout_owners a JOIN wb_checkout_owners b ON a.checkout=b.checkout AND a.task!=b.task
            JOIN wb_fixes f ON f.task=a.task JOIN wb_fixes g ON g.task=b.task JOIN tasks t ON t.id=b.task
            WHERE a.task=NEW.id AND (f.branch=g.branch OR f.fix=g.fix) AND t.status NOT IN ('done','archived'))
        BEGIN SELECT RAISE(ABORT,'Another active card owns this checkout branch or fix.'); END""")

def strict_workers(c,profiles=None):
    if profiles is None:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='wb_delivery_workers'").fetchone():
            return []
        return [r[0] for r in c.execute("SELECT profile FROM wb_delivery_workers ORDER BY profile")]
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}",name) for name in profiles):
        raise ValueError("Use Hermes profile names.")
    with kb.write_txn(c):
        _policy_tables(c)
        c.execute("CREATE TABLE IF NOT EXISTS wb_delivery_workers(profile TEXT PRIMARY KEY)")
        c.execute("DELETE FROM wb_delivery_workers")
        c.executemany("INSERT INTO wb_delivery_workers VALUES(?)",[(p,) for p in set(profiles)])
        c.execute("""CREATE TRIGGER IF NOT EXISTS wb_require_worker_workspace BEFORE UPDATE OF status ON tasks
            WHEN NEW.status='running' AND OLD.status='ready' AND NEW.assignee IN (SELECT profile FROM wb_delivery_workers)
            AND (NEW.workspace_kind IS NOT 'worktree' OR NEW.workspace_path IS NULL OR NOT EXISTS (
                SELECT 1 FROM wb_fixes f WHERE f.task=NEW.id AND f.branch=NEW.branch_name))
            BEGIN SELECT RAISE(IGNORE); END""")
    return sorted(set(profiles))

def join_review_group(conn,task,target,group):
    """Inside card creation, append a future sibling to an existing review hold."""
    conn.execute("""CREATE TABLE IF NOT EXISTS wb_review_groups(
        task TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,target TEXT NOT NULL,group_key TEXT NOT NULL,
        holding INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("CREATE INDEX IF NOT EXISTS wb_review_group_members ON wb_review_groups(target,group_key)")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS wb_end_group_review AFTER UPDATE OF status ON tasks
        WHEN NEW.status IN ('done','archived') AND NEW.status!=OLD.status
        BEGIN UPDATE wb_review_groups SET holding=0 WHERE task=NEW.id; END""")
    group=group.strip().casefold()
    conn.execute("INSERT INTO wb_review_groups(task,target,group_key) VALUES(?,?,?)",(task,target,group))
    for (parent,) in conn.execute("""SELECT g.task FROM wb_review_groups g JOIN tasks t ON t.id=g.task
                                   WHERE target=? AND group_key=? AND holding=1 AND t.status NOT IN ('done','archived')""",(target,group)):
        _hold_sibling(conn,parent,task)

def _hold_sibling(conn,parent,child):
    if conn.execute("SELECT 1 FROM task_links WHERE parent_id=? AND child_id=?",(parent,child)).fetchone():
        return
    if kb._would_cycle(conn,parent,child):
        raise ValueError("A sibling needs to finish before this card. Reconcile the review group with its prerequisites.")
    kb._link(conn,parent,child)
    conn.execute("UPDATE tasks SET status='todo' WHERE id=? AND status='ready'",(child,))
    kb._append_event(conn,child,"linked",{"parent":parent,"child":child,"reason":"Waiting on sibling review"})
    kb._inherit_notify_subs(conn,child,(parent,))

def hold_review_group(conn,task):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_review_groups'").fetchone():
        return
    group=conn.execute("SELECT target,group_key FROM wb_review_groups WHERE task=?",(task,)).fetchone()
    if not group: return
    siblings=conn.execute("""SELECT g.task,t.status FROM wb_review_groups g JOIN tasks t ON t.id=g.task
        WHERE target=? AND group_key=? AND g.task!=? AND t.status NOT IN ('done','archived')""",(*group,task)).fetchall()
    if any(status in ("running","review") for _,status in siblings):
        raise ValueError("A sibling in this review group is already active. Finish or park its run before handoff.")
    for sibling,_ in siblings:
        _hold_sibling(conn,task,sibling)
    conn.execute("UPDATE wb_review_groups SET holding=1 WHERE task=?",(task,))

def parse_at(text):
    value=datetime.fromisoformat(text.replace("Z","+00:00"))
    if value.tzinfo is None: raise ValueError("Include a timezone offset in the release time.")
    return int(value.timestamp())

def schedule(c,tid,text,reason):
    when=parse_at(text)
    if when<=time.time(): raise ValueError("Choose a future release time.")
    # Only the event that actually parked this card can release it.
    # The stock scheduling method commits its event and the machine-readable timing note together.
    why=f"Waiting on schedule until {text}"+(f" — {reason.strip()}" if reason.strip() else "")
    if not kb.schedule_task(c,tid,reason=why):
        raise ValueError("This card cannot be scheduled from its current state.")
    return {"release_at":when,"reason":why}

def release_due(path):
    with kbc.connect_closing(path) as c:
        rows=c.execute("""SELECT t.id,e.id AS eid,e.payload FROM tasks t JOIN task_events e ON e.id=(
         SELECT MAX(id) FROM task_events WHERE task_id=t.id AND kind='scheduled') WHERE t.status='scheduled'""").fetchall()
        for r in rows:
            note=json.loads(r["payload"] or "{}").get("reason") or ""
            m=re.match(r"^Waiting on schedule until (\S+)",note)
            if not m: continue
            try: due=parse_at(m[1])
            except ValueError: continue
            if due>time.time(): continue
            with kb.write_txn(c):
                # Fence manual release and re-schedules between scan and promotion.
                allowed=c.execute("""SELECT id FROM tasks WHERE id=? AND status='scheduled'
                      AND (SELECT MAX(id) FROM task_events WHERE task_id=? AND kind='scheduled')=?""",(r["id"],r["id"],r["eid"])).fetchone()
                if not allowed: continue
                landing=kb._landing_status_after_parents(c,r["id"])
                c.execute("UPDATE tasks SET status=?,last_failure_error=NULL WHERE id=?",(landing,r["id"]))
                kb._append_event(c,r["id"],"unblocked",{"status":landing,"reason":"Scheduled time reached","schedule_event":r["eid"]})

def overview(c):
    rows=c.execute("""SELECT t.id,t.title,t.assignee,t.status,COALESCE(r.started_at,t.started_at) AS started_at,
                      t.created_at,t.last_failure_error,t.block_kind FROM tasks t LEFT JOIN task_runs r ON r.id=t.current_run_id
                      WHERE t.status IN ('blocked','running','scheduled')""").fetchall()
    workers={}; waiting=[]
    for r in rows:
        role=r["assignee"] or "Unassigned"
        event=c.execute("SELECT created_at,payload FROM task_events WHERE task_id=? AND kind IN ('blocked','gave_up','scheduled') ORDER BY id DESC LIMIT 1",(r["id"],)).fetchone()
        info=json.loads(event["payload"] or "{}") if event else {}
        reason=info.get("reason") or r["last_failure_error"] or r["block_kind"] or "No reason recorded"
        since=(r["started_at"] if r["status"]=="running" else event["created_at"] if event else r["created_at"]) or r["created_at"]
        row=dict(id=r["id"],title=r["title"],role=role,status=r["status"],since=since,reason=reason)
        if r["status"]!="running": waiting.append(row)
        if r["status"]!="scheduled":
            by_status=workers.setdefault(role,{})
            if r["status"] not in by_status or since<by_status[r["status"]]["since"]: by_status[r["status"]]=row
    from collections import Counter
    if strict_workers(c):
        for r in c.execute("""SELECT t.id,t.title,t.assignee,t.created_at FROM tasks t WHERE t.status='ready' AND
                t.assignee IN (SELECT profile FROM wb_delivery_workers) AND (t.workspace_kind IS NOT 'worktree' OR
                t.workspace_path IS NULL OR NOT EXISTS (SELECT 1 FROM wb_fixes f WHERE f.task=t.id AND f.branch=t.branch_name))"""):
            waiting.append(dict(id=r["id"],title=r["title"],role=r["assignee"],status="awaiting worktree",
                since=r["created_at"],reason="This delivery profile requires a registered repository worktree card."))
    counts=Counter()
    for row in c.execute("SELECT task_id,payload FROM task_events WHERE kind='crashed' AND created_at>=?",(time.time()-86400,)):
        payload=json.loads(row["payload"] or "{}")
        counts[(row["task_id"],payload.get("exit_code"))]+=1
    return {"workers":workers,"waiting":waiting,"crashes":[{"task":t,"exit_code":code,"count":n} for (t,code),n in counts.items()]}
