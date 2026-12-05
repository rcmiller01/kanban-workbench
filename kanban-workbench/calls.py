"""Account for owned Kanban worker requests at the Hermes transport boundary."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from functools import wraps
import hashlib
import json
import math
import os
import re
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from hermes_constants import get_default_hermes_root

_inside = ContextVar("workbench_transport",default=False)

def directory():
    return Path(get_default_hermes_root())/"plugin-data"/"kanban-workbench"

def connect():
    directory().mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(directory()/"calls.sqlite",timeout=12,isolation_level=None)
    c.row_factory=sqlite3.Row
    c.executescript("""CREATE TABLE IF NOT EXISTS calls(
        id TEXT PRIMARY KEY, board TEXT, task TEXT, run INTEGER, role TEXT, provider TEXT, model TEXT,
        pool TEXT, started REAL, sent REAL, ended REAL, state TEXT, reserved INTEGER DEFAULT 0,
        prompt INTEGER, output INTEGER, cache_read INTEGER, cache_write INTEGER, usd REAL, ttft REAL);
        CREATE INDEX IF NOT EXISTS calls_board ON calls(board,started);
        CREATE TABLE IF NOT EXISTS tool_wait(id TEXT PRIMARY KEY,board TEXT,task TEXT,run INTEGER,role TEXT,started REAL);
        CREATE INDEX IF NOT EXISTS calls_card ON calls(board,task,run);""")
    return c

def owner():
    from agent.delegation_context import owned_kanban_task
    task=owned_kanban_task()
    if not task:
        return None
    from hermes_cli import kanban_db as kb
    from tools.kanban_tools import _worker_run_id
    run=_worker_run_id(task)
    path=Path(kb.kanban_db_path()).resolve()
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as conn:
        row=conn.execute("""SELECT r.profile FROM tasks t JOIN task_runs r ON r.id=t.current_run_id
            WHERE t.id=? AND r.task_id=t.id AND r.id=? AND r.ended_at IS NULL AND t.status='running' AND t.assignee=r.profile""",
            (task,run)).fetchone()
    if row is None:
        raise InterruptedError("The Kanban worker no longer owns an active run.")
    return str(path),task,run,row[0]

def load_policy():
    path=directory()/"call-policy.json"
    return json.loads(path.read_text(encoding="utf8")) if path.is_file() else {}

def require_route(identity,provider,model):
    board,task,_,role=identity
    if role not in ("planner","orchestrator","reviewer"): return
    with closing(sqlite3.connect(Path(board).as_uri()+"?mode=ro",uri=True)) as c:
        own=c.execute("""SELECT payload FROM task_events WHERE task_id=? AND kind='workbench_route'
            ORDER BY id DESC""",(task,))
        choices=[r[role] for (raw,) in own if role in (r:=json.loads(raw))][:1]
        if not choices:
            parents=c.execute("""WITH RECURSIVE parents(id) AS (
                SELECT parent_id FROM task_links WHERE child_id=? UNION SELECT l.parent_id FROM task_links l JOIN parents p ON l.child_id=p.id)
                SELECT payload FROM task_events JOIN parents ON task_id=parents.id WHERE kind='workbench_team_route'""",(task,))
            choices=[r[role] for (raw,) in parents if role in (r:=json.loads(raw))]
    def matches(p,m):
        if p!=provider: return False
        if p=="openrouter" and "/" in m:
            return m.casefold()==str(model).casefold()
        return m.casefold().split("/")[-1]==str(model).casefold().split("/")[-1]
    if any(not matches(p,m) for p,m in choices):
        raise InterruptedError("This frontier route has no approved estimate for the card. Preview and select the fallback in Workbench.")

@contextmanager
def slot(endpoint, limit, timeout):
    if not limit:
        yield
        return
    if type(limit) is not int or not 1<=limit<=64:
        raise ValueError("Endpoint slots must be between 1 and 64.")
    key=hashlib.sha256(endpoint.encode()).hexdigest()
    deadline=time.monotonic()+timeout
    while True:
        for i in range(limit):
            lock=sqlite3.connect(directory()/f"slot-{key}-{i}.sqlite",timeout=0)
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                lock.close()
                if getattr(exc,"sqlite_errorcode",None) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                    continue
                raise
            try:
                yield
            finally:
                lock.close()
            return
        if time.monotonic()>=deadline:
            raise InterruptedError("Timed out waiting for the configured local model slots.")
        time.sleep(0.05)

def admit(c,call,identity,policy,payload,mode):
    from agent.chat_completion_helpers import estimate_request_context_tokens
    board,_,_,role=identity
    config=policy.get("boards",{}).get(board,{})
    maximum=config.get("tokens")
    request=payload
    reserve=0
    c.execute("BEGIN IMMEDIATE")
    try:
        if maximum is not None:
            review=config.get("review_reserve",0)
            cap=config.get("max_output")
            if any(type(v) is not int for v in (maximum,review,cap)) or not (0<=review<maximum and cap>0):
                raise ValueError("A board token budget needs a positive max_output and a smaller review_reserve.")
            spent=c.execute("SELECT COALESCE(SUM(COALESCE(prompt+output,reserved)),0) FROM calls WHERE board=?",(board,)).fetchone()[0]
            estimated=max(1,estimate_request_context_tokens(payload))
            reviewer=role in config.get("reviewers",["reviewer"])
            with closing(sqlite3.connect(Path(board).as_uri()+"?mode=ro",uri=True)) as native:
                due=native.execute("""SELECT t.id,json_extract(e.payload,'$.diff_bytes') FROM tasks t JOIN task_events e ON
                    e.id=(SELECT MAX(id) FROM task_events WHERE task_id=t.id AND kind='workbench_handoff')
                    WHERE t.status='review'""").fetchall()
            for_other_reviews=sum(math.ceil(size/4)+cap for tid,size in due if size is not None and (not reviewer or tid!=identity[1]))
            headroom=maximum-spent-estimated-max(for_other_reviews,0 if reviewer else review)
            keys=[k for k in ("max_tokens","max_completion_tokens","max_output_tokens") if k in payload]
            if not keys:
                if mode in ("codex_responses","responses","openai_responses"):
                    keys=["max_output_tokens"]
                elif mode in ("chat_completions","anthropic_messages"):
                    keys=["max_tokens"]
                else:
                    raise InterruptedError("No supported output cap for this transport.")
            output=min([cap,headroom]+[payload[k] for k in keys if payload.get(k) is not None])
            if output < 1:
                raise InterruptedError("Kanban board token budget reached. Review the allowance before resuming.")
            request={**payload,**dict.fromkeys(keys,output)}
            reserve=estimated+output
        c.execute("UPDATE calls SET state='generating',sent=?,reserved=? WHERE id=?",(time.time(),reserve,call))
        c.commit()
    except BaseException:
        c.rollback()
        raise
    return request

def wrap(native):
    @wraps(native)
    def measured(agent,api_kwargs,*args,**kwargs):
        if _inside.get():
            return native(agent,api_kwargs,*args,**kwargs)
        identity=owner()
        if not identity:
            return native(agent,api_kwargs,*args,**kwargs)
        policy=load_policy()
        endpoint=str(getattr(agent,"base_url","") or "").rstrip("/")
        pool=policy.get("endpoints",{}).get(endpoint,{})
        call=uuid4().hex
        token=_inside.set(True)
        try:
            with closing(connect()) as c:
                c.execute("""INSERT INTO calls(id,board,task,run,role,provider,model,pool,started,state)
                    VALUES(?,?,?,?,?,?,?,?,?,'queued')""",(call,*identity,agent.provider,agent.model,
                    hashlib.sha256(endpoint.encode()).hexdigest(),time.time()))
                try:
                    with slot(endpoint,pool.get("slots"),float(pool.get("wait_seconds",120))):
                        if owner()!=identity:
                            raise InterruptedError("Card assignment changed while waiting.")
                        require_route(identity,agent.provider,agent.model)
                        request=admit(c,call,identity,policy,api_kwargs,agent.api_mode)
                        stamp=[time.monotonic(),None]
                        agent._workbench_token_clock=stamp
                        try:
                            response=native(agent,request,*args,**kwargs)
                        finally:
                            agent._workbench_token_clock=None
                    usage=agent._usage_summary_for_api_request_hook(response) or {}
                    raw=getattr(response,"usage",None)
                    cost=raw.get("cost") if isinstance(raw,dict) else getattr(raw,"cost",None)
                    cash=cost if agent.provider=="openrouter" and isinstance(cost,(int,float)) and math.isfinite(cost) and cost>=0 else None
                    c.execute("""UPDATE calls SET ended=?,state=?,prompt=?,output=?,cache_read=?,cache_write=?,
                        ttft=?,usd=? WHERE id=?""",(time.time(),"complete" if usage else "usage_unknown",
                        usage.get("prompt_tokens"),usage.get("output_tokens"),usage.get("cache_read_tokens"),
                        usage.get("cache_write_tokens"),stamp[1],cash,call))
                    return response
                except BaseException:
                    # A dispatched request can incur a charge even if the client lost the response.
                    c.execute("UPDATE calls SET ended=?,state=CASE WHEN sent IS NULL THEN 'refused' ELSE 'outcome_unknown' END WHERE id=?",
                              (time.time(),call))
                    raise
        finally:
            _inside.reset(token)
    measured._workbench=True
    return measured

def install():
    from agent import chat_completion_helpers as transport
    for name in ("interruptible_api_call","interruptible_streaming_api_call"):
        native=getattr(transport,name)
        if not getattr(native,"_workbench",False):
            setattr(transport,name,wrap(native))
    native=transport._StreamingCall._emit_text
    if not getattr(native,"_workbench",False):
        @wraps(native)
        def emit(stream,text):
            clock=getattr(stream.agent,"_workbench_token_clock",None)
            if text and clock and clock[1] is None:
                clock[1]=time.monotonic()-clock[0]
            return native(stream,text)
        emit._workbench=True
        transport._StreamingCall._emit_text=emit
    from tools import calls as tools_runtime
    execute=tools_runtime._execute_tool
    if not getattr(execute,"_workbench",False):
        @wraps(execute)
        def execution(*args,**kwargs):
            identity=owner()
            if not identity:
                return execute(*args,**kwargs)
            wait=uuid4().hex
            with closing(connect()) as c:
                c.execute("INSERT INTO tool_wait VALUES(?,?,?,?,?,?)",(wait,*identity,time.time()))
                try:
                    return execute(*args,**kwargs)
                finally:
                    c.execute("DELETE FROM tool_wait WHERE id=?",(wait,))
        execution._workbench=True
        tools_runtime._execute_tool=execution

def archived_receipts(conn,task):
    """Show older session totals separately. A reused session cannot be assigned to one run."""
    result=[]
    for row in conn.execute("""SELECT id,profile,json_extract(metadata,'$.worker_session_id') FROM task_runs
            WHERE task_id=? AND ended_at IS NOT NULL AND json_valid(metadata)""",(task,)):
        run,profile,session=row
        if not session or not profile or not re.fullmatch(r"[\w.-]+",profile) or profile in (".",".."):
            continue
        multiplicity=conn.execute("""SELECT count(*) FROM task_runs WHERE profile=? AND json_valid(metadata)
            AND json_extract(metadata,'$.worker_session_id')=?""",(profile,session)).fetchone()[0]
        item={"run":run,"role":profile}
        if multiplicity!=1:
            result.append({**item,"status":"shared_session"})
            continue
        path=Path(get_default_hermes_root())/"profiles"/profile/"state.db"
        if not path.is_file():
            continue
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as state:
            state.row_factory=sqlite3.Row
            columns={r[1] for r in state.execute("PRAGMA table_info(sessions)")}
            keys=[k for k in ("billing_provider","model","api_call_count","input_tokens","output_tokens",
                  "cache_read_tokens","cache_write_tokens","actual_cost_usd") if k in columns]
            if not keys or "id" not in columns: continue
            receipt=state.execute("SELECT "+",".join(keys)+" FROM sessions WHERE id=?",(session,)).fetchone()
            if receipt:
                item.update(dict(receipt))
                if item.get("billing_provider")!="openrouter":
                    item.pop("actual_cost_usd",None)
                result.append(item)
    return result

def report(board,task=None):
    params=(str(board),)
    where="WHERE board=?"
    if task:
        where+=" AND task=?"
        params+=(task,)
    with closing(connect()) as c:
        attempts=[dict(r) for r in c.execute("""SELECT task,run,role,provider,model,COUNT(*) attempts,
            COUNT(sent) admitted,SUM(prompt) prompt,SUM(output) output,SUM(cache_read) cache_read,
            SUM(cache_write) cache_write,SUM(usd) reported_usd,COUNT(usd) priced_calls,
            SUM(sent IS NOT NULL AND prompt IS NULL) unmetered_calls FROM calls """+where+
            " GROUP BY task,run,role,provider,model ORDER BY MIN(started) DESC LIMIT 500",params)]
        windows={}
        for hours in (5,24):
            windows[str(hours)]=[dict(r) for r in c.execute("""SELECT role,provider,COUNT(sent) admitted,
                SUM(prompt) prompt,SUM(output) output,SUM(usd) reported_usd,COUNT(usd) priced_calls
                FROM calls """+where+" AND started>=? GROUP BY role,provider",(*params,time.time()-3600*hours))]
        recent=[dict(r) for r in c.execute("""SELECT task,run,role,state,started,sent,ended,ttft,
                sent-started AS queue_seconds,ended-sent AS transport_seconds FROM calls """+where+
                " ORDER BY started DESC LIMIT 50",params)]
        days=[dict(r) for r in c.execute("""SELECT date(started,'unixepoch') AS utc_day,role,provider,
                COUNT(sent) admitted,SUM(prompt) prompt,SUM(output) output,SUM(usd) reported_usd,COUNT(usd) priced_calls
                FROM calls """+where+" AND started>=strftime('%s','now','start of day','-6 days') GROUP BY utc_day,role,provider ORDER BY utc_day DESC",params)]
        waits=[dict(r) for r in c.execute("SELECT task,role,run,started,'waiting_for_tool' AS state FROM tool_wait "+where,params)]
        active=[dict(r) for r in c.execute("SELECT task,role,run,started,state FROM calls "+where+" AND ended IS NULL",params)]
    with closing(sqlite3.connect(Path(board).as_uri()+"?mode=ro",uri=True)) as native:
        current={r[0] for r in native.execute("SELECT current_run_id FROM tasks WHERE status='running'")}
        receipts=archived_receipts(native,task) if task else []
    return {"attempts":attempts,"rolling_hours":windows,"days_utc":days,"recent":recent,"active":[r for r in waits+active if r["run"] in current],
            "native_session_totals":receipts}
