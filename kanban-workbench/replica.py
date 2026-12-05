"""Refresh an explicitly configured read-only board snapshot."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import hashlib
from hermes_constants import get_default_hermes_root

def snapshot(path, output, *, mirror_id=None):
    if output.suffix.lower() != ".json":
        raise ValueError("Choose a JSON file for the board snapshot.")
    # A read transaction includes committed WAL records and pins all rows to one instant.
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT id,title,status,assignee,created_at,started_at,completed_at FROM tasks ORDER BY id"
        )
        result = {"schema": 1, "as_of": datetime.now(timezone.utc).isoformat(),
                  "cards": [dict(row) for row in rows]}
    if mirror_id:
        result["source"]=mirror_id
        if output.exists():
            prior=json.loads(output.read_text(encoding="utf-8"))
            if not isinstance(prior,dict) or prior.get("source")!=mirror_id:
                raise ValueError("Replica destination belongs to another snapshot or file.")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as f:
        temporary = Path(f.name)
        try:
            json.dump(result, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)


def refresh(path, config=None):
    config=config or Path(get_default_hermes_root())/"plugin-data"/"kanban-workbench"/"replicas.json"
    if not config.is_file(): return
    destinations=json.loads(config.read_text(encoding="utf-8"))
    source=str(path.resolve())
    if source not in destinations: return
    target=Path(destinations[source])
    if not target.is_absolute() or not target.parent.is_dir():
        raise ValueError("Replica destination is unavailable.")
    snapshot(path,target,mirror_id=hashlib.sha256(source.encode()).hexdigest())


