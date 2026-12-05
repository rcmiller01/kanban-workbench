"""Offline tests of the packaged fork using a throwaway native Hermes board."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from unittest.mock import patch
import httpx

here=Path(__file__).resolve().parent
tmp=tempfile.TemporaryDirectory(dir=here)
root=Path(tmp.name)
os.environ["HERMES_HOME"]=str(root)
db=root/"kanban.db"
os.environ["HERMES_KANBAN_DB"]=str(db)
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
from fastapi.testclient import TestClient
from fastapi import FastAPI
kb.init_db(db)
src=here/"kanban-workbench"
hook_spec=importlib.util.spec_from_file_location("workbench_hook_test",src/"__init__.py")
hooks=importlib.util.module_from_spec(hook_spec);hook_spec.loader.exec_module(hooks)
spec=importlib.util.spec_from_file_location("workbench_test_api",src/"dashboard"/"plugin_api.py")
api=importlib.util.module_from_spec(spec);sys.modules[spec.name]=api;spec.loader.exec_module(api)
budget=api._wb.module("budget");ops=api._wb.module("operations");forge=api._wb.module("forges")
budget.home=lambda:root
budget.profile_model=lambda p:("openrouter","openai/gpt-6.2-astra")
def snapshot(p,provider):
    return {"available":True,"plan":"test","usd":5 if provider=="openrouter" else None,
            "windows":{} if provider=="openrouter" else {"Weekly":{"reset":"next","used":95}}}
budget.usage=snapshot
app=FastAPI();app.include_router(api.router);client=TestClient(app)
checks=[]
def yes(name,ok):
    assert ok,name
    checks.append(name)

q=client.post("/workbench/preview",json={"units":100,"role":"reviewer"}).json()
yes("Five-dollar account shows a priced fallback comparison",q["routes"][0]["remaining"]==5 and q["routes"][0]["range"][1]>5)
yes("Uncalibrated subscription has no invented percentage",q["routes"][1]["windows"][0]["range"] is None)
body={"assignee":"reviewer","title":"Synthetic test","budget_quote":q["quote"],"budget_route":"openai-codex"}
yes("Unknown-cost switch refused",client.post("/tasks",json=body).status_code==400)
yes("Normal fork route requires a preview for team launch",client.post("/tasks",json={"title":"test","assignee":"planner"}).status_code==409)
body["budget_route"]="openrouter";body["triage"]=True
r=client.post("/tasks",json=body);assert r.status_code==200,r.text
tid=r.json()["task"]["id"]
yes("Used launch quote cannot create another card",client.post("/tasks",json=body).status_code==409)
bad=client.post("/tasks",json={"title":"PR","template":"PR","triage":True})
yes("Missing PR template fields refused",bad.status_code==400)
with kbc.connect_closing(db) as c:
    other=kb.create_task(c,title="Synthetic parent")
    child=kb.create_task(c,title="Timed child",parents=[other])
    c.execute("UPDATE tasks SET status='scheduled' WHERE id=?",(child,))
    with kb.write_txn(c):kb._append_event(c,child,"scheduled",{"reason":"Waiting on schedule until 2000-01-01T00:00:00Z"})
    ops.release_due(db)
    yes("Due card still waits on its prerequisite",kb.get_task(c,child).status=="todo")
    later=kb.create_task(c,title="Future")
    ops.schedule(c,later,"2100-01-01T00:00:00Z","planned")
    ops.release_due(db)
    yes("Future card stays scheduled and has a reason",kb.get_task(c,later).status=="scheduled" and "2100" in next(t["reason"] for t in ops.overview(c)["waiting"] if t["id"]==later))
    prparams={"completion_contract":"org/repo","branch_name":"work/issue"}
    ops.register_fix(c,other,prparams,"issue-1")
    try:ops.check_duplicate(c,prparams,"issue-2")
    except ValueError: yes("Concurrent work on same registered branch refused",True)
    else:raise AssertionError("duplicate accepted")

profile=root/"profiles"/"reviewer";profile.mkdir(parents=True)
state=sqlite3.connect(profile/"state.db")
state.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY,billing_provider TEXT,model TEXT,actual_cost_usd REAL)")
def learned(i,exclusive=True,reset="next",paid=False):
    provider="openrouter" if paid else "openai-codex"
    start=time.time()-120
    q=budget.preview(db,1,"reviewer",provider,"gpt-6.2-astra",exclusive)
    with kbc.connect_closing(db) as c, closing(budget.store()) as ledger:
        card=kb.create_task(c,title="Isolated sample "+str(i),assignee="reviewer")
        run=kb.claim_task(c,card,expect_assignee="reviewer")
        session="s"+str(i)
        state.execute("INSERT INTO sessions VALUES(?,?,?,?)",(session,provider,"gpt-6.2-astra",0.3 if paid else None));state.commit()
        kb.complete_task(c,card,result="tested",metadata={"worker_session_id":session},expected_run_id=run.current_run_id,fire_lifecycle_hook=False)
        c.execute("UPDATE tasks SET completed_at=? WHERE id=?",(start+30,card))
        c.execute("UPDATE task_runs SET started_at=?,ended_at=? WHERE task_id=?",(start+3,start+30,card))
        budget.bind(ledger,db,q["quote"],card)
        rec=ledger.execute("SELECT payload FROM forecasts WHERE id=?",(q["quote"],)).fetchone()
        payload=json.loads(rec[0]);payload["snapshots"][provider]["windows"]={"Weekly":{"reset":reset,"used":85}}
        ledger.execute("UPDATE forecasts SET created=?,payload=? WHERE id=?",(start,json.dumps(payload),q["quote"]))
        # Each synthetic job occupies its own interval.
        c.execute("UPDATE task_runs SET started_at=?,ended_at=? WHERE task_id<>?",(start-600,start-400,card))
        budget.collect(db)
        return json.loads(ledger.execute("SELECT observation FROM forecasts WHERE id=?",(q["quote"],)).fetchone()[0])
yes("Native completed-session dollars feed learning",learned(0,paid=True)["usd_per_item"]==0.3)
yes("Shared subscription usage excluded",not learned(1,False)["points"])
yes("Reset-crossing windows excluded",not learned(2,reset="other")["points"])
for i in range(3,6):assert learned(i)["points"]=={"Weekly":10}
q=budget.preview(db,1,"reviewer")
yes("Three eligible observations produce a ten-point warning with five left",q["routes"][1]["windows"][0]["range"]==[10,10] and q["routes"][1]["windows"][0]["remaining"]==5)
chosen=client.post("/tasks",json={"title":"Approved test switch","triage":True,"assignee":"reviewer","budget_quote":q["quote"],"budget_route":"openai-codex"})
yes("Explicit priced switch applies to a single new card",chosen.status_code==200 and chosen.json()["task"]["provider_override"]=="openai-codex")
state.close()
cfg={"origin":"https://forge.example","repository":"org/repo","required_checks":["unit"]}
head="a"*40;base="b"*40
def serve(req):
    assert req.method=="GET"
    if req.url.path.endswith("/pulls/2"):
        return httpx.Response(200,json={"head":{"sha":head,"ref":"fix"},"base":{"sha":base,"ref":"main"},"state":"open","merged":False,"mergeable":True})
    return httpx.Response(200,json=[{"context":"unit","id":2,"status":"success"}] if req.url.params["page"]=="1" else [])
with httpx.Client(transport=httpx.MockTransport(serve)) as cli:
    evidence=forge.forge_state(cfg,2,cli)
    yes("Forgejo exact-head named CI context checked over GET only",evidence["head"]==head and evidence["configured_checks_pass"])
    yes("Missing required Forgejo context is not green",not forge.forge_state({**cfg,"required_checks":["missing"]},2,cli)["configured_checks_pass"])
repo=root/"demo";repo.mkdir()
for argv in (["init","-q"],["-c","user.name=sample","-c","user.email=sample@localhost","commit","-q","--allow-empty","-m","sample"]):
    subprocess.run(["git","-C",str(repo),*argv],check=True)
yes("Local Git checkout reports pinned base without remote access",forge.local_state({"path":str(repo),"base":"HEAD"})["includes_base"])
subprocess.run(["git","-C",str(repo),"checkout","-qb","feature"],check=True)
bare=root/"bare";subprocess.run(["git","clone","-q","--bare",str(repo),str(bare)],check=True)
yes("Bare on-disk repository can supply commit evidence",forge.local_state({"path":str(bare),"base":"HEAD"})["bare"])
linked=root/"linked worktree"
subprocess.run(["git","-C",str(repo),"worktree","add","-qb","separate",str(linked)],check=True)
linkstate=forge.local_state({"path":str(repo),"base":"refs/heads/feature"},"separate")
yes("Local card review follows the linked worktree for its branch",Path(linkstate["path"]).resolve()==linked.resolve() and linkstate["branch"]=="separate")
try:
    forge.forge_state({**cfg,"base_branch":"staging"},2,httpx.Client(transport=httpx.MockTransport(serve)))
except ValueError:
    yes("Wrong Forgejo target branch rejected",True)
else: raise AssertionError("wrong target accepted")
def new_template(**extra):
    return {"title":"Local fix","template":"repository","repository_target":"demo","triage":True,
            "branch_name":"feature","body":"Verify output","workspace_path":str(repo),"fix_key":"issue-9",**extra}
with patch.object(forge,"targets",return_value={"demo":{"kind":"git","path":str(repo),"base":"HEAD"}}):
    resp=client.post("/tasks",json=new_template(review_group="release")); assert resp.status_code==200,resp.text
    card=resp.json()["task"]["id"]
    sibling=client.post("/tasks",json=new_template(branch_name="next",fix_key="issue-10",triage=False,review_group="release")).json()["task"]["id"]
    def done(): return client.patch("/tasks/"+card,json={"status":"done"})
    yes("Registered local template creates a worktree card",resp.json()["task"]["workspace_kind"]=="worktree")
    yes("Duplicate repository branch or issue refused",client.post("/tasks",json=new_template(fix_key="new")).status_code==400 and client.post("/tasks",json=new_template(branch_name="other")).status_code==400)
    yes("Managed card cannot close without a handoff",done().status_code==400)
    yes("Worker completion hook holds an unreviewed managed card",hooks.gate_worker("kanban_complete",{"task_id":card})["action"]=="block")
    hand=client.post("/workbench/handoffs/"+card,json={"target":"demo","reviewer":"test-reviewer"});assert hand.status_code==200,hand.text
    later_sibling=client.post("/tasks",json=new_template(branch_name="later",fix_key="issue-11",triage=False,review_group="release")).json()["task"]["id"]
    with kbc.connect_closing(db) as c:
        yes("Review handoff holds existing siblings and siblings added during review",all(kb.get_task(c,x).status=="todo" and kb.claim_task(c,x) is None for x in (sibling,later_sibling)))
    sha=hand.json()["revision"]["head"]
    yes("Handoff records reviewer and exact commit",hand.json()["reviewer"]=="test-reviewer" and len(sha)==40)
    yes("Handoff alone cannot close a card",done().status_code==400)
    data={"head":sha,"proof":"Two checks passed","reviewer":"test-reviewer"}
    def review(**kwargs):return client.post("/workbench/proof/"+card,json={**data,**kwargs})
    yes("Wrong reviewer and empty proof refused",review(reviewer="someone").status_code==400 and review(proof=" ").status_code==400)
    yes("Pasted proof is attached to the reviewed revision",review().status_code==200)
    yes("Worker completion hook admits the reviewed revision",hooks.gate_worker("kanban_complete",{"task_id":card}) is None)
    (repo/"dirty").write_text("test")
    yes("Dirty Git checkout prevents completion",done().status_code==400)
    (repo/"dirty").unlink()
    subprocess.run(["git","-C",str(repo),"-c","user.name=test","-c","user.email=t@localhost","commit","--allow-empty","-qm","another"],check=True)
    yes("New head invalidates previous review at close",done().status_code==400)
    yes("Worker completion hook refuses stale evidence",hooks.gate_worker("kanban_complete",{"task_id":card})["action"]=="block")
    hand=client.post("/workbench/handoffs/"+card,json={"target":"demo","reviewer":"test-reviewer"})
    assert review(head=hand.json()["revision"]["head"]).status_code==200
    with kbc.connect_closing(db) as c:
        c.execute("UPDATE tasks SET status='ready' WHERE id=?",(card,))
        kb.claim_task(c,card)
    completed=done()
    assert completed.status_code==200,completed.text
    yes("New handoff and verification permit closing at the new head",completed.json()["task"]["status"]=="done")
    with kbc.connect_closing(db) as c:
        yes("Native completion releases review-group dependencies",all(kb.get_task(c,x).status=="ready" for x in (sibling,later_sibling)))
pr_open=True
pr_head=subprocess.check_output(["git","-C",str(repo),"rev-parse","HEAD"],text=True).strip()
base=subprocess.check_output(["git","-C",str(repo),"rev-parse","HEAD^"],text=True).strip()
pr_status="success"
def forge_server(request):
    assert request.method=="GET"
    if request.url.path.endswith("/pulls"):
        return httpx.Response(200,json=[])
    if request.url.path.endswith("/pulls/3"):
        return httpx.Response(200,json={"head":{"sha":pr_head,"ref":"feature"},"base":{"sha":base,"ref":"main"},
                       "state":"open" if pr_open else "closed","merged":not pr_open,"mergeable":True})
    return httpx.Response(200,json=[{"context":"unit","id":6,"status":pr_status}] if request.url.params["page"]=="1" else [])
real_forge=forge.forge_state
cfg={**cfg,"kind":"forgejo","checkout":str(repo),"base_branch":"main"}
check_prs=forge.check_open_prs
with httpx.Client(transport=httpx.MockTransport(forge_server)) as transport, patch.object(forge,"targets",return_value={"lan":cfg}), patch.object(forge,"forge_state",side_effect=lambda config,n:real_forge(config,n,transport)), patch.object(forge,"check_open_prs",side_effect=lambda config,b,k:check_prs(config,b,k,transport)):
    resp=client.post("/tasks",json=new_template(repository_target="lan"));assert resp.status_code==200,resp.text
    card=resp.json()["task"]["id"]
    assert client.post("/workbench/handoffs/"+card,json={"target":"lan","number":3,"reviewer":"test-reviewer"}).status_code==200
    data={"proof":"Tests passed on the LAN runner","reviewer":"test-reviewer","head":pr_head}
    yes("Forgejo review accepted for registered PR head and CI",review().status_code==200)
    pr_status="failure"
    yes("CI turning red after review prevents close",done().status_code==400)
    pr_status="success";pr_head=base
    yes("Forgejo head advancing after review prevents close",done().status_code==400)
    pr_open=False
    yes("Merged Forgejo PR reported as merged",client.get("/workbench/repositories/lan?number=3").json()["state"]=="merged")
def duplicate_page(req):
    page=req.url.params["page"]
    return httpx.Response(200,json={"1":[{"number":1,"head":{"ref":"feature","repo":{"full_name":"fork/repo"}}}],
             "2":[{"number":7,"body":"Workbench-Fix: ISSUE-9","head":{"ref":"feature","repo":{"full_name":"org/repo"}}}],"3":[]}[page])
with httpx.Client(transport=httpx.MockTransport(duplicate_page)) as transport:
    for branch,key in [("feature","another-fix"),("other","issue-9")]:
        try: check_prs(cfg,branch,key,transport)
        except ValueError as exc: yes("Open Forgejo PR blocks duplicate "+("branch" if branch=="feature" else "fix key"),"#7" in str(exc))
        else:raise AssertionError("duplicate admitted")
from hermes_cli import kanban_pr_acceptance as native_pr
with patch.object(native_pr,"_api",return_value=[{"number":14,"head":{"ref":"branch","repo":{"full_name":"org/repo"}}}]) as read:
    try: forge.check_github_prs("org/repo","branch","unrelated",None)
    except ValueError as exc:yes("GitHub template detects the exact open branch via a read-only fixture","#14" in str(exc))
    else:raise AssertionError("duplicate branch admitted")
    forge.check_github_prs("https://github.com/org/repo/pull/14","branch","fix-1",None)
    yes("Explicitly targeting an existing PR is allowed",read.call_count==2)
sys.path.insert(0,str(src))
import cli as workbench_cli
snap=root/"snapshot.json";workbench_cli.snapshot(db,snap)
snapshot=json.loads(snap.read_text())
yes("Offline snapshot includes board state and excludes proof and card bodies",card in {r["id"] for r in snapshot["cards"]} and all(set(r)=={"id","title","assignee","status","started_at","completed_at","created_at"} for r in snapshot["cards"]))
replica=api._wb.module("replica"); mirror=root/"private-mirror.json"; config=root/"replicas.json"
config.write_text(json.dumps({str(db.resolve()):str(mirror)}))
replica.refresh(db,config)
with kbc.connect_closing(db) as c: replica_card=kb.create_task(c,title="Later snapshot")
replica.refresh(db,config)
yes("Configured replica refresh publishes new cards on the next maintenance pass",replica_card in {r["id"] for r in json.loads(mirror.read_text())["cards"]})
mirror.write_text('{"unrelated":true}')
try:replica.refresh(db,config)
except ValueError:yes("Foreign replica destination preserved",json.loads(mirror.read_text())=={"unrelated":True})
else:raise AssertionError("unrelated file overwritten")

# The plugin registers into the actual Hermes dispatcher and worker paths.
from hermes_cli import kanban_db_dispatch as dispatch, kanban_pr_acceptance_store as acceptance
from tools import kanban_tools as worker
class Registry:
    def register_tool(self, **tool): self.review = tool["handler"]
    def register_hook(self, name, callback): pass
registry=Registry()
hooks.register(registry)
hooks.register(registry)
from gateway.kanban_watchers_notifier import _KanbanNotification
from types import SimpleNamespace
events=[kb.Event(i,"t","crashed",{"exit_code":code},0) for i,code in enumerate((1,1,2))]
notice=SimpleNamespace(d={"events":events},head="fixture")
messages=[_KanbanNotification.format_event(notice,e) for e in events]
yes("Gateway formats repeated crashes in one delivery as one notice and preserves a different exit",
    messages[0] is None and "2 consecutive crashes" in messages[1] and bool(messages[2]))
rt=api._runtime
with kbc.connect_closing(db) as c:
    def dead_card(code,review_lane=False):
        t=kb.create_task(c,title="Exit fixture",assignee="reviewer",max_retries=1)
        if review_lane:
            c.execute("UPDATE tasks SET status='review' WHERE id=?",(t,))
        run=(kb.claim_review_task if review_lane else kb.claim_task)(c,t)
        # Use an actual exited interpreter and persist its result with the native claim.
        proc=subprocess.Popen([sys.executable,"-c",f"raise SystemExit({code})"])
        rc=proc.wait()
        c.execute("UPDATE tasks SET started_at=?,worker_pid=? WHERE id=?",(int(time.time())-650,proc.pid,t))
        with kb.write_txn(c):
            kb._append_event(c,t,"worker_result",{"pid":proc.pid,"claim_lock":run.claim_lock,"exit_code":rc},run_id=run.current_run_id)
        return t
    interrupted=[dead_card(130,i==5) for i in range(6)]
    c.execute("UPDATE tasks SET consecutive_failures=1 WHERE id=?",(interrupted[-1],))
    crash=dead_card(1)
    reported=dispatch.detect_crashed_workers(c)
    yes("Six simultaneous exit-130 workers kept out of crash accounting",not set(reported).intersection(interrupted) and crash in reported)
    yes("One-retry cards requeue after interruption, with the reviewer returned to review",
        [kb.get_task(c,t).status for t in interrupted]==["ready"]*5+["review"])
    yes("Interruptions preserve existing failure counts",all(kb.get_task(c,t).consecutive_failures==0 for t in interrupted[:-1]) and kb.get_task(c,interrupted[-1]).consecutive_failures==1)
    yes("Each interrupted attempt has one durable outcome and is safe to sweep twice",not dispatch.detect_crashed_workers(c) and all(c.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=? AND outcome='interrupted'",(t,)).fetchone()[0]==1 for t in interrupted))
    yes("Genuine exit 1 retains the native trip at an existing one-failure limit",kb.get_task(c,crash).status=="blocked")
    rt.enable_retry_floor(c)
    floor=kb.create_task(c,title="Retry floor",max_retries=1)
    yes("Enabled retry floor applies to existing and newly created cards",kb.get_task(c,crash).max_retries==2 and kb.get_task(c,floor).max_retries==2)
    c.execute("UPDATE tasks SET max_retries=8 WHERE id=?",(floor,))
    yes("Higher retry budgets survive migration and editing",rt.enable_retry_floor(c)==0 and kb.get_task(c,floor).max_retries==8)
    yes("An interrupted worker can actually reclaim its card",kb.claim_task(c,interrupted[0]) is not None)
    expired=dead_card(130,True)
    c.execute("UPDATE tasks SET claim_expires=? WHERE id=?",(int(time.time())-90,expired))
    kb.release_stale_claims(c)
    yes("Expired lease after a long restart preserves the interrupt and review lane",
        kb.get_task(c,expired).status=="review" and kb.get_task(c,expired).consecutive_failures==0
        and c.execute("SELECT outcome FROM task_runs WHERE task_id=?",(expired,)).fetchone()[0]=="interrupted")
    for code,kind in [(0,"clean_exit"),(kb.KANBAN_RATE_LIMIT_EXIT_CODE,"rate_limited"),(kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE,"terminal_provider")]:
        yes("Preserved native classification "+kind,dispatch._classify_dead_worker(123,None,code).kind==kind)
    with patch.object(dispatch,"_worker_log_exit_code",return_value=130):
        yes("Unbound historical exit trailer cannot waive an unrelated crash",dispatch._classify_dead_worker(123,None,task_id="fixture").run_outcome=="crashed")
    rt.require_board_reviews(c)
    plain=kb.create_task(c,title="Worker-created plain card",assignee="implementer")
    imp=kb.claim_task(c,plain)
    with patch.dict(os.environ,{"HERMES_KANBAN_TASK":plain,"HERMES_KANBAN_RUN_ID":str(imp.current_run_id)}),patch.object(forge,"targets",return_value={"demo":{"kind":"git","path":str(repo),"base":"HEAD"}}):
        def task_tool(fn,args): return json.loads(fn(args))
        refusal=task_tool(worker._handle_complete,{"summary":"I think it is done"})
        yes("Real kanban_complete handler refuses an unreviewed local-only card",bool(refusal.get("error")) and kb.get_task(c,plain).status=="running")
        handoff=task_tool(registry.review,{"action":"handoff","target":"demo","reviewer":"reviewer"})
        assert handoff.get("ok"),handoff
        head=handoff["receipt"]["revision"]["head"]
        evidence={"action":"pass","proof":"Local verification passed","head":head}
        yes("Implementation worker cannot award its own passing review","error" in task_tool(registry.review,evidence))
        submitted=task_tool(worker._handle_request_review,{"reviewer":"reviewer","summary":"Ready for review"})
        assert kb.get_task(c,plain).status=="review",submitted
        rev=kb.claim_review_task(c,plain,expect_assignee="reviewer")
        yes("Former implementation claim cannot write a reviewer receipt","error" in task_tool(registry.review,evidence))
        with patch.dict(os.environ,{"HERMES_KANBAN_RUN_ID":str(rev.current_run_id)}):
            passed=task_tool(registry.review,evidence)
            assert passed.get("ok"),passed
            yes("Passing evidence is bound to the claimed review run",passed["receipt"]["review_run"]==rev.current_run_id)
            fresh=acceptance.prepare_acceptance(c,plain,rev.current_run_id,{})
            assert fresh
            assert task_tool(registry.review,evidence)["ok"]
            with kb.write_txn(c):
                yes("Proof replaced between preflight and terminal write invalidates the captured receipt",not acceptance.record_acceptance(c,plain,fresh))
            check=task_tool(worker._handle_complete,{"summary":"Reviewed exact commit"})
            assert kb.get_task(c,plain).status=="done",check
            yes("Real worker request-review, reviewer claim, proof and kanban_complete reach done",True)
            yes("Verified close consumes the transaction-local review grant",c.execute("SELECT count(*) FROM wb_review_grant").fetchone()[0]==0)
    t=kb.create_task(c,title="Unintegrated process")
    result=subprocess.run([sys.executable,"-B",str(src/"kanban.py"),"complete",t,"--result","unreviewed"],
                          capture_output=True,text=True,timeout=35)
    assert "handoff" in (result.stdout+result.stderr).lower(),(result.returncode,result.stdout[-1200:],result.stderr[-1600:])
    yes("A separately launched Hermes CLI cannot complete a card without handoff",result.returncode!=0 and "handoff" in (result.stdout+result.stderr).lower() and kb.get_task(c,t).status!="done")
    demo={"kind":"git","path":str(repo),"base":"HEAD"}
    inventory=root/"plugin-data"/"kanban-workbench"/"repositories.json"
    inventory.parent.mkdir(exist_ok=True,parents=True)
    inventory.write_text(json.dumps({"demo":demo}))
    cli_card=kb.create_task(c,title="Reviewed CLI close")
    with patch.object(forge,"targets",return_value={"demo":demo}):
        transfer=client.post("/workbench/handoffs/"+cli_card,json={"target":"demo","reviewer":"operator"})
        assert transfer.status_code==200,transfer.text
        sha=transfer.json()["revision"]["head"]
        assert client.post("/workbench/proof/"+cli_card,json={"head":sha,"proof":"Observed check passed","reviewer":"operator"}).status_code==200
    result=subprocess.run([sys.executable,"-B",str(src/"kanban.py"),"complete",cli_card,"--result","Reviewed"],capture_output=True,text=True,timeout=35)
    assert kb.get_task(c,cli_card).status=="done",result.stderr+result.stdout
    yes("Fresh CLI process can close the verified card through the native command",True)
    for status in ("done","archived"):
        try:
            with closing(sqlite3.connect(db)) as bare_conn:
                bare_conn.execute("UPDATE tasks SET status=? WHERE id=?",(status,t))
        except sqlite3.IntegrityError as exc:
            yes("Unintegrated writer blocked for "+status,"Workbench review" in str(exc))
        else: raise AssertionError("terminal gate bypassed")
    try:
        with kb.write_txn(c):
            c.execute("INSERT INTO wb_review_grant VALUES(?,1)",(t,))
    except sqlite3.IntegrityError:
        yes("Aborted close cannot leave behind a reusable review grant",not c.execute("SELECT * FROM wb_review_grant").fetchall())
    else:raise AssertionError("unused grant committed")
print(json.dumps({"checks":checks},indent=2))
