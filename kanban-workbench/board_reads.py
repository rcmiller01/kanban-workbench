"""Scope the expensive history and graph reads to the cards in this response."""

def changed(conn, since, latest):
    if since is None or since < 0 or since > latest:
        return None
    rows = conn.execute("SELECT task_id,kind,payload FROM task_events WHERE id>? ORDER BY id LIMIT 501", (since,)).fetchall()
    if len(rows) > 500:
        return None
    ids = {row[0] for row in rows}
    # Removed edges can no longer be recovered from the current graph.
    if any("link" in row[1] or not row[0] for row in rows):
        return None
    if ids:
        params = tuple(ids)
        marks = ",".join("?" for _ in params)
        for parent, child in conn.execute(
            f"SELECT parent_id,child_id FROM task_links WHERE parent_id IN ({marks}) OR child_id IN ({marks})",
            params + params,
        ):
            ids.update((parent,child))
    return ids


def details(conn, tasks, diagnostics, kb):
    links, comments, progress, warnings, summaries, starts = {}, {}, {}, {}, {}, {}
    for offset in range(0, len(tasks), 350):
        batch = tasks[offset:offset+350]
        ids = [task.id for task in batch]
        marks = ",".join("?" for _ in ids)
        for task, amount in conn.execute(f"SELECT child_id,COUNT(*) FROM task_links WHERE child_id IN ({marks}) GROUP BY child_id",ids):
            links[task] = {"parents":amount,"children":0}
        for task, total, done in conn.execute(f"""SELECT parent_id,COUNT(*),SUM(t.status='done') FROM task_links l
                JOIN tasks t ON t.id=l.child_id WHERE parent_id IN ({marks}) GROUP BY parent_id""",ids):
            links.setdefault(task,{"parents":0})["children"] = total
            progress[task] = {"total":total,"done":done}
        comments.update(conn.execute(f"SELECT task_id,COUNT(*) FROM task_comments WHERE task_id IN ({marks}) GROUP BY task_id",ids))
        warnings.update(diagnostics(conn,[task.id for task in batch if task.status!="archived"]))
        summaries.update(kb.latest_summaries(conn,ids))
        starts.update(kb.current_run_started_ats(conn,ids))
    return links,comments,progress,warnings,summaries,starts

def manifest(conn,columns,tenant,workflow,step,archived):
    conditions=[] if archived else ["status!='archived'"]
    params=[]
    for field,value in (("tenant",tenant),("workflow_template_id",workflow),("current_step_key",step)):
        if value is not None:
            conditions.append(field+"=?")
            params.append(value)
    where=" WHERE "+" AND ".join(conditions) if conditions else ""
    rows=conn.execute("SELECT id,status,completed_at FROM tasks"+where+" ORDER BY priority DESC,created_at ASC",params)
    order={name:[] for name in columns}
    done=[]
    for task,status,completed in rows:
        if status=="done":
            done.append((completed is not None,completed or 0,task))
        else:
            order[status if status in order else "todo"].append(task)
    order["done"]=[task for _,_,task in sorted(done,reverse=True)]
    return order
