"""Regression checks for portable Workbench features on a disposable Hermes board."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import importlib.util
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

here=Path(__file__).resolve().parent
tmp=tempfile.TemporaryDirectory(dir=here)
root=Path(tmp.name)
db=root/"kanban.db"
os.environ.update(HERMES_HOME=str(root),HERMES_KANBAN_DB=str(db),GIT_NO_LAZY_FETCH="1")
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
from fastapi.testclient import TestClient
from fastapi import FastAPI
kb.init_db(db)
spec=importlib.util.spec_from_file_location("audit_api",here/"kanban-workbench/dashboard/plugin_api.py")
api=importlib.util.module_from_spec(spec)
sys.modules[spec.name]=api
spec.loader.exec_module(api)
app=FastAPI()
app.include_router(api.router)
client=TestClient(app)
checks=[]
def yes(name,ok):
    assert ok,name
    checks.append(name)
def rejects(name,fn,contains):
    try:
        fn()
    except (ValueError,RuntimeError,InterruptedError,sqlite3.IntegrityError) as exc:
        yes(name,contains.lower() in str(exc).lower())
    else:
        raise AssertionError(name)
with kbc.connect_closing(db) as c:
    parent=kb.create_task(c,title="Parent")
    child=kb.create_task(c,title="Original",parents=[parent],assignee="original")
    audit_before=c.execute("SELECT COUNT(*) FROM task_events WHERE task_id=?",(child,)).fetchone()[0]
    r=client.patch("/tasks/"+child,json={"status":"ready","assignee":"new","title":"Changed","priority":4})
    t=kb.get_task(c,child)
    yes("Rejected compound PATCH preserves owner, title, priority and events",r.status_code==409 and
        (t.assignee,t.title,t.priority)==("original","Original",0) and audit_before==c.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id=?",(child,)).fetchone()[0])
    r=client.patch("/tasks/"+child,json={"status":"done","result":"requested","assignee":"replacement"})
    yes("Original mixed owner and Done reproduction returns 409 with the original owner",r.status_code==409 and kb.get_task(c,child).assignee=="original")
    r=client.patch("/tasks/"+child,json={"status":"triage","title":"Edited","assignee":"new","priority":4,
                                         "model_override":"example","reasoning_effort":"medium"})
    t=kb.get_task(c,child)
    yes("Accepted compound PATCH persists all fields and native events",r.status_code==200 and
        (t.status,t.title,t.assignee,t.priority,t.reasoning_effort,t.model_override)==("triage","Edited","new",4,"medium","example"))
    r=client.patch("/tasks/"+child,json={"priority":9,"title":" "})
    yes("Metadata validation leaves no partial write",r.status_code==400 and kb.get_task(c,child).priority==4)
    t=kb.create_task(c,title="Lease",assignee="a")
    claim=kb.claim_task(c,t)
    r=client.patch("/tasks/"+t,json={"status":"ready","assignee":"b"})
    yes("Claimed reassignment rolls back lifecycle changes too",r.status_code==409 and kb.get_task(c,t).current_run_id==claim.current_run_id)
    r=client.patch("/tasks/"+parent,json={"status":"blocked"})
    yes("Unexplained dashboard block is refused",r.status_code==400)
    r=client.post("/tasks/bulk",json={"ids":[parent],"status":"blocked","block_reason":"Fixture dependency"})
    yes("Bulk block stores the visible reason",r.status_code==200 and "Fixture dependency" in
        str(api._wb.module("operations").overview(c)["waiting"]))
    ops=api._wb.module("operations")
    ops.strict_workers(c,["delivery"])
    t=kb.create_task(c,title="Unregistered worker",assignee="delivery")
    yes("Native worker claim refuses an unmanaged checkout for a strict profile",kb.claim_task(c,t) is None)
    p=kb.create_task(c,title="Plan",assignee="planner")
    yes("Planner without a checkout still claims normally",kb.claim_task(c,p) is not None)

repo=root/"project"
repo.mkdir()
def git(*args):
    return subprocess.check_output(["git","-C",str(repo),"-c","user.name=test","-c","user.email=t@localhost",*args],
         stderr=subprocess.DEVNULL,text=True).strip()
git("init","-q","-b","main")
git("config","core.autocrlf","false")
(repo/"data.txt").write_text("before\n")
git("add",".");git("commit","-qm","initial")
base=git("rev-parse","HEAD")
git("switch","-qc","fix")
def commit(content):
    (repo/"data.txt").write_text(content)
    git("add",".");git("commit","-qm","edit")
    return git("rev-parse","HEAD")
head=commit("one\n")
forge=api._wb.module("forges")
reviews=api._wb.module("reviews")
cases=[{"name":"visible","image":"sha256:"+"a"*64,"argv":["sh","tests/public.sh"]}]
cfg={"kind":"git","path":str(repo),"base":"main","public_checks":cases}
dispatch_subprocess=subprocess.run
def fixture_container(cmd,**kwargs):
    if cmd[0]!="docker":
        return dispatch_subprocess(cmd,**kwargs)
    assert "--network=none" in cmd and "--pull=never" in cmd and "--read-only" in cmd and cases[0]["image"] in cmd
    entry=next(v for v in cmd if v.startswith("type=bind,source="))
    archive=entry.removeprefix("type=bind,source=").split(",target=")[0]
    with tarfile.open(archive) as contents:
        assert contents.extractfile("data.txt").read().splitlines()==[b"one"]
    return SimpleNamespace(returncode=0)
with patch.object(subprocess,"run",side_effect=fixture_container):
    yes("Public checker passes the pinned Git archive to a network-isolated container command",reviews.run_public(str(repo),head,cases)==(None,""))
body={"title":"Review candidate","body":"Acceptance","assignee":"delivery","template":"repository","repository_target":"fixture",
      "workspace_path":str(repo),"branch_name":"fix","fix_key":"fixture-1"}
with patch.object(forge,"targets",return_value={"fixture":cfg}),kbc.connect_closing(db) as c:
    rejects("An unpinned public-check image is refused",lambda:reviews.public_contract({"public_checks":[dict(cases[0],image="latest")]}),"digest")
    rejects("Required planner-authored examples block admission when missing",lambda:reviews.public_contract(dict(cfg,require_public_cases=True)),"planner")
    fence=chr(96)*3
    frozen=reviews.public_contract(dict(cfg,require_public_cases=True),fence+'workbench-cases\n{"visible":[{"input":"hello"}]}\n'+fence)
    yes("Public examples become immutable input data for the registered check",frozen[0]["cases"]==[{"input":"hello"}] and "cases" not in cases[0])
    made=client.post("/tasks",json=body)
    assert made.status_code==200,made.text
    t=made.json()["task"]["id"]
    claim=kb.claim_task(c,t)
    yes("Managed claim accepted under strict worker policy",claim is not None)
    rejects("Native review request cannot skip public handoff",lambda:kb.request_review(c,t,reviewer="reviewer",force=True),"public checks")
    def hand():
        e=forge.local_state(cfg,"fix")
        return reviews.handoff(c,t,"fixture",None,"reviewer",e,api._runtime.enroll,lambda:claim.current_run_id)
    with patch.object(reviews,"run_public",return_value=(None,"")) as runner:
        hand()
        yes("Handoff executes the registered suite on the card commit",runner.call_args.args==(str(repo),head,cases))
        kb.request_review(c,t,reviewer="reviewer",force=True)
        review_run=kb.claim_review_task(c,t)
        hook_spec=importlib.util.spec_from_file_location("wb_audit_hook",here/"kanban-workbench/__init__.py")
        hook=importlib.util.module_from_spec(hook_spec);hook_spec.loader.exec_module(hook)
        with patch.object(api._wb.module("calls"),"owner",return_value=(str(db),t,review_run.current_run_id,"reviewer")):
            first_review=hook.review_context(is_first_turn=True)["context"]
            yes("Initial reviewer receives caller, evidence and maintainability guidance",
                all(phrase in first_review for phrase in ("affected caller", "public check", "readability")))
        with patch.object(api._wb.module("calls"),"owner",return_value=(str(db),t,claim.current_run_id,"delivery")):
            yes("Implementer receives no reviewer instructions",hook.review_context(is_first_turn=True) is None)
        reviews.verify(c,t,forge.inspect_target,proof="suite passed",reviewer="reviewer",expected_head=head)
        assert kb.request_changes(c,t,reason="handle a second case",expected_run_id=review_run.current_run_id)[0]
        rejects("Requested changes invalidate an earlier pass",lambda:reviews.verify(c,t,forge.inspect_target),"evidence")
        claim=kb.claim_task(c,t)
        hand()
        same=reviews.compare(c,t,forge)
        yes("Same-commit resubmission shows the previous reviewer finding",same["same_commit"] and same["patch"]=="" and same["finding"]=="handle a second case")
        head=commit("two\n")
        hand()
        delta=client.get("/workbench/changes/"+t).json()
        yes("Review history returns the real Git diff between submissions","+two" in delta["patch"] and "-one" in delta["patch"] and not delta["truncated"])
        assert kb.request_review(c,t,reviewer="reviewer",force=True)
        rr=kb.claim_review_task(c,t)
        with patch.object(api._wb.module("calls"),"owner",return_value=(str(db),t,rr.current_run_id,"reviewer")):
            ctx=hook.review_context(is_first_turn=True)["context"]
            yes("Returning reviewer receives the same quality guidance alongside the revision evidence",ctx.startswith(first_review))
            yes("The fresh reviewer turn receives the incremental patch and exact revisions","+two" in ctx and head in ctx and hook.review_context(is_first_turn=False) is None)
        assert kb.request_changes(c,t,reason="another revision",expected_run_id=rr.current_run_id)[0]
        claim=kb.claim_task(c,t)
        hand()
        reviews.verify(c,t,forge.inspect_target,proof="rerun passed",reviewer="reviewer",expected_head=head)
        with patch.object(reviews,"run_public",return_value=("visible","fixture failure")):
            rejects("A fresh verification failure blocks native completion",lambda:kb.complete_task(c,t,result="done",force=True),"no longer pass")
        yes("Refused close keeps the current worker claim",kb.get_task(c,t).current_run_id==claim.current_run_id)
    with patch.object(reviews,"run_public",return_value=("visible","fixture failure")):
        rejects("First failed check returns feedback to the implementer",hand,"fixture failure")
        rejects("Repeating the same failed revision is idempotent",hand,"fixture failure")
        yes("Duplicate failure never consumes another attempt",c.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='workbench_public_failure'",(t,)).fetchone()[0]==1)
        head=commit("three\n")
        rejects("Repeated failure on another candidate requests replanning",hand,"fixture failure")
        linked=c.execute("SELECT t.assignee FROM task_links l JOIN tasks t ON t.id=l.parent_id WHERE l.child_id=?",(t,)).fetchone()
        yes("Replan creates one planner dependency and releases the old worker run",linked and linked[0]=="planner" and kb.get_task(c,t).status in ("todo","blocked"))
    rejects("Protected branch patterns are checked at launch",lambda:forge.validate_workspace(dict(cfg,protected_branches=["release/*"]),str(repo),"release/stable"),"separate")
    delivery=api._wb.module("delivery")
    yes("Managed worker rejects direct main push, implicit push and structured PR merge",all((
        delivery.check("terminal",{"command":"git push origin HEAD:refs/heads/main"},"fix"),
        delivery.check("terminal",{"command":"git push"},"fix"),
        delivery.check("mcp_github_merge_pull_request",{},"fix"))))
    yes("Worker can publish its explicit branch and inspect a PR",delivery.check("terminal",{"command":"git push -u origin fix && gh pr view 4"},"fix") is None)
    digest=git("rev-parse","HEAD")
    github_binding={"target":"org/project","github":"org/project","checkout":str(repo),"profile":None}
    from hermes_cli import kanban_pr_acceptance as native
    pr={"state":"open","merged":False,"mergeable":True,"head":{"ref":"fix","sha":digest},"base":{"ref":"main","sha":base}}
    receipt={"ok":True,"head_sha":digest,"checks":[{"name":"unit","classification":"success"}]}
    with patch.object(native,"_api",return_value=pr),patch.object(native,"collect_acceptance",return_value=receipt):
        g=forge.github_state(github_binding,7)
        yes("GitHub evidence pins both SHAs, validates ancestry and reports required CI",g["includes_base"] and g["configured_checks_pass"] and g["checks"]["unit"]["state"]=="success")
    with patch.object(native,"_api",side_effect=[pr,dict(pr,head={"ref":"fix","sha":base})]),patch.object(native,"collect_acceptance",return_value=receipt):
        rejects("Head changing during the GitHub review read is rejected",lambda:forge.github_state(github_binding,7),"moved")
    # Exercise the real gate on a GitHub template using fixture responses only.
    gh_body=dict(body,template="PR",repository_target=None,completion_contract="org/project",branch_name="fix",fix_key="gh-fixture")
    with patch.object(forge,"check_github_prs"),patch.object(native,"_assignee_profile_home",return_value=None),patch.object(native,"_api",return_value=pr),patch.object(native,"collect_acceptance",return_value=receipt):
        yes("Two repository aliases cannot reserve the same physical checkout branch",client.post("/tasks",json=gh_body).status_code==400)
        pr["head"]["ref"]="feature-github"
        gh_body["branch_name"]="feature-github"
        created=client.post("/tasks",json=gh_body)
        assert created.status_code==200,created.text
        gh_card=created.json()["task"]["id"]
        assert client.post("/workbench/handoffs/"+gh_card,json={"target":"org/project","number":7,"reviewer":"r"}).status_code==200
        yes("GitHub template enrolls the native worker path for review as well as CI",bool(reviews.latest(c,gh_card,"workbench_repository")[1].get("github")))
        yes("Passing GitHub CI alone cannot close the managed card",client.patch("/tasks/"+gh_card,json={"status":"done","result":"ok"}).status_code==400)
    active=api._wb.module("kanban_active_pr")
    with patch.object(forge,"respawn_sources",return_value={"https://fixture.test/team/project/pulls/":{}}):
        api._runtime.install_respawn(active,forge)
    from hermes_cli import kanban_db_respawn_guard as guard
    lan=kb.create_task(c,title="LAN respawn")
    kb.add_comment(c,lan,"fixture","https://fixture.test/team/project/pulls/45")
    with patch.object(forge,"respawn_state",return_value="OPEN"):
        yes("An open PR linked on a registered Forgejo keeps the native respawn hold",guard.check_respawn_guard(c,lan)=="active_pr")
    active._pr_state_cache.clear()
    with patch.object(forge,"respawn_state",return_value="MERGED"):
        yes("A merged Forgejo PR lifts the native guard and records an audit event",guard.check_respawn_guard(c,lan) is None and reviews.latest(c,lan,"respawn_guard_lifted")[0])

calls=api._wb.module("calls")
identity=(str(db),"synthetic",100,"worker")
calls.directory=lambda:root/"usage"
agent=SimpleNamespace(provider="openrouter",model="fixture",base_url="http://fixture.local:8080/v1",api_mode="chat_completions",
    _usage_summary_for_api_request_hook=lambda r:{"prompt_tokens":10,"output_tokens":10,"cache_read_tokens":3,"cache_write_tokens":2})
response=SimpleNamespace(usage=SimpleNamespace(cost=0.25))
seen=[]
def send(a,payload):
    seen.append(payload["max_tokens"])
    return response
policy={"boards":{str(db):{"tokens":60,"review_reserve":20,"max_output":20}}}
with patch.object(calls,"load_policy",return_value=policy),patch.object(calls,"owner",return_value=identity):
    measured=calls.wrap(send)
    measured(agent,{"messages":[],"max_tokens":100})
    measured(agent,{"messages":[],"max_tokens":100})
    rejects("Regular calls cannot consume the reserved reviewer allowance",lambda:measured(agent,{"messages":[],"max_tokens":100}),"budget")
    yes("Transport output is capped before sending",len(seen)==2 and seen[0]==20 and seen[1]<=19)
    with patch.object(calls,"owner",return_value=(*identity[:3],"reviewer")):
        measured(agent,{"messages":[],"max_tokens":100})
    stats=calls.report(db)
    yes("Reviewer can use the reserve and metering includes cache, roles and reported cash",sum(a["reported_usd"] for a in stats["attempts"])==.75 and
        {a["role"] for a in stats["attempts"]}=={"worker","reviewer"} and sum(a["cache_read"] for a in stats["attempts"])==9)
    yes("Both rolling usage windows include the three admitted requests",all(sum(r["admitted"] for r in w)==3 for w in stats["rolling_hours"].values()))
with patch.object(calls,"owner",return_value=None):
    calls.wrap(send)(agent,{"max_tokens":50})
    yes("Interactive chat keeps its original request and creates no board receipt",seen[-1]==50 and len(calls.report(db)["recent"])==4)
lock=threading.Lock()
active=peak=0
def concurrent(i):
    global active,peak
    with calls.slot("fixture-endpoint",2,2):
        with lock: active+=1;peak=max(peak,active)
        time.sleep(.12)
        with lock: active-=1
with ThreadPoolExecutor(max_workers=5) as pool:
    list(pool.map(concurrent,range(5)))
yes("Five competing requests overlap up to exactly two endpoint slots",peak==2)
with calls.slot("single",1,2):
    def compete():
        with calls.slot("single",1,.05): pass
    rejects("An occupied endpoint refuses a timed-out waiter",compete,"timed out")
with calls.slot("single",1,.05):
    yes("An acquired slot is reusable immediately after transport returns",True)
with patch.object(calls,"owner",return_value=identity),patch.object(calls,"load_policy",return_value={}),patch.object(agent,"provider","openai-codex"):
    calls.wrap(send)(agent,{"max_tokens":30})
    yes("Subscription receipts never count as OpenRouter cash",next(r for r in calls.report(db)["attempts"] if r["provider"]=="openai-codex")["reported_usd"] is None)

with kbc.connect_closing(db) as c:
    parent=kb.create_task(c,title="Priced team")
    child=kb.create_task(c,title="Review findings",assignee="reviewer",parents=[parent])
    with kb.write_txn(c):
        kb._append_event(c,parent,"workbench_team_route",{"reviewer":["openai-codex","example"]})
    scope=(str(db),child,9,"reviewer")
    rejects("Unpriced cloud fallback on a descendant is stopped before transport",lambda:calls.require_route(scope,"openrouter","openai/example"),"approved")
    budget=api._wb.module("budget")
    with patch.object(budget,"profile_model",return_value=("openai-codex","gpt-6.2-astra")),patch.object(budget,"usage",
            return_value={"available":True,"plan":"test","usd":6,"windows":{}}):
        q=client.post("/workbench/preview",json={"units":1,"role":"reviewer"}).json()
        selection=client.post("/workbench/routes/"+child,json={"quote":q["quote"],"provider":"openrouter"})
        yes("Priced route confirmation is bound to the open card and applies on its next dispatch",
            selection.status_code==200 and kb.get_task(c,child).provider_override=="openrouter")
        calls.require_route(scope,"openrouter","openai/gpt-6.2-astra")
        yes("The explicitly approved route passes the runtime guard",True)
        yes("A used switch quote cannot be reused",client.post("/workbench/routes/"+child,json={"quote":q["quote"],"provider":"openrouter"}).status_code==400)
    reset="2090-01-01T09:00:00+00:00"
    snap={"available":True,"plan":"fixture","usd":10,"windows":{"weekly":{"reset":reset,"used":99}}}
    with patch.object(budget,"profile_model",return_value=("openai-codex","gpt-6.2-astra")),patch.object(budget,"usage",return_value=snap):
        q=client.post("/workbench/preview",json={"role":"reviewer","deadline":"2090-01-02T12:00:00Z"}).json()
        r=client.post("/tasks",json={"title":"After quota reset","assignee":"reviewer","budget_quote":q["quote"],"budget_wait_until":reset})
        yes("Waiting for a quoted reset creates an unclaimable scheduled card in one transaction",r.status_code==200 and r.json()["task"]["status"]=="scheduled" and kb.claim_task(c,r.json()["task"]["id"]) is None)
    with patch.object(budget,"profile_model",return_value=("openrouter","openai/gpt-6.2-astra")),patch.object(budget,"usage",return_value=snap),patch.object(budget,"pool_key",return_value="shared"):
        q=client.post("/workbench/preview",json={"role":"planner"}).json()
        started=client.post("/tasks",json={"title":"Quoted other job","assignee":"planner","budget_quote":q["quote"]})
        next_quote=client.post("/workbench/preview",json={"role":"reviewer"}).json()
        yes("Two frontier profiles see each other's open forecasts in a declared shared pool",started.status_code==200 and
            next_quote["routes"][0]["outstanding_forecast"]==q["routes"][0]["range"][1])
    from gateway.kanban_watchers_notifier import _KanbanNotification
    deliveries=[]
    async def fake_send(notice):
        deliveries.append(notice.format_event(notice.d["events"][0]))
        return notice.fixture_ok
    with patch.object(_KanbanNotification,"_send_pings",fake_send):
        api._runtime.install_notices()
        ev=kb.Event(1,"t","crashed",{"exit_code":4},0)
        notice=SimpleNamespace(d={"events":[ev]},head="fixture",send_passive=True,is_push_adapter=True,board_slug="b",
                              sub_profile="r",sub_key=("t","web","chat",""),fixture_ok=False)
        notice.format_event=lambda e:_KanbanNotification.format_event(notice,e)
        asyncio.run(_KanbanNotification._send_pings(notice))
        notice.fixture_ok=True
        asyncio.run(_KanbanNotification._send_pings(notice))
        asyncio.run(_KanbanNotification._send_pings(notice))
        yes("Crash notices suppress repeat deliveries only after success and preserve wake formatting",
            bool(deliveries[0]) and bool(deliveries[1]) and deliveries[2] is None and bool(notice.format_event(ev)))
    from tools import calls as real_tools
    from agent import chat_completion_helpers as transport
    tool_agent=kb.create_task(c,title="Tool lease",assignee="delivery-test")
    claim=kb.claim_task(c,tool_agent)
    tool_scope=(str(db),tool_agent,claim.current_run_id,"delivery-test")
    def tool_body(*args,**kwargs):
        assert any(r["state"]=="waiting_for_tool" and r["task"]==tool_agent for r in calls.report(db)["active"])
        with calls.slot("single",1,.1): pass
        return "done"
    with patch.object(real_tools,"_execute_tool",side_effect=tool_body) as fake,patch.object(calls,"owner",return_value=tool_scope):
        fake._workbench=False
        calls.install()
        yes("The real tool dispatch adapter exposes tool wait without holding a model slot",
            real_tools._execute_tool("fixture",{}, {},None,None,None)=="done" and not calls.report(db)["active"])
    clock_agent=SimpleNamespace(_workbench_token_clock=[time.monotonic(),None],_fire_stream_delta=lambda text:None)
    transport._StreamingCall._emit_text(SimpleNamespace(agent=clock_agent,_fire_first_delta=lambda:None,deltas_were_sent={}),"text")
    yes("TTFT records the first assistant text event",clock_agent._workbench_token_clock[1] is not None)

with kbc.connect_closing(db) as c,kb.write_txn(c):
    c.executemany("INSERT INTO tasks(id,title,status,created_at,tenant) VALUES(?,?,?,?,?)",
        [(f"archive-{i}","Old","archived",i,"scale") for i in range(3000)]+[(f"visible-{i}","Current","ready",i,"scale") for i in range(120)])
    c.executemany("INSERT INTO task_comments(task_id,author,body,created_at) VALUES(?,'fixture','example',1)",
                  [(f"archive-{i}",) for i in range(3000)])
    kb._link(c,"visible-0","visible-1")
def fetch(since):
    return api.get_board(tenant="scale",include_archived=False,board=None,workflow_template_id=None,current_step_key=None,since=since)
full=fetch(None)
cursor=full["latest_event_id"]
with kbc.connect_closing(db) as c:
    kb.add_comment(c,"visible-1","fixture","changed")
rows=lambda b:[t for col in b["columns"] for t in col["tasks"]]
with patch("time.time",return_value=time.time()):
    delta=fetch(cursor)
    matching={t["id"]:t for t in rows(fetch(None))}
yes("Cursor refresh includes the changed card and graph neighbor",{t["id"] for t in rows(delta)}=={"visible-1","visible-0"} and len(delta["order"]["ready"])==120)
for task in rows(delta):
    assert task==matching[task["id"]],{k:(v,matching[task["id"]].get(k)) for k,v in task.items() if v!=matching[task["id"]].get(k)}
yes("Delta details equal the matching cards from a cold full read at the same instant",True)
yes("Future cursor triggers a full recovery read",fetch(2**40)["order"] is None)
bench={"archived":3000,"visible":120,"changed":1,"samples":7}
for name,since in (("full",None),("delta",cursor)):
    elapsed=[]
    for _ in range(7):
        start=time.perf_counter()
        result=fetch(since)
        elapsed.append((time.perf_counter()-start)*1000)
    bench[name]={"median_ms":round(statistics.median(elapsed),2),"json_bytes":len(json.dumps(result).encode())}
yes("Incremental board response reduces payload on the archive fixture",bench["delta"]["json_bytes"]<bench["full"]["json_bytes"]*.2)
# Exercise the same dashboard, tool, dependency and reviewer-run paths used by the fork.
from tools import kanban_tools as native_tools
class PlanToolRegistry:
    def register_tool(self, **tool):
        self.handle=tool["handler"]

plan_tools=PlanToolRegistry()
api._wb.module("worker_review").register(plan_tools,api._wb)
def plan_action(task,run,**args):
    with patch.dict(os.environ,{"HERMES_KANBAN_TASK":task,"HERMES_KANBAN_RUN_ID":str(run)}):
        return json.loads(plan_tools.handle(args))

with kbc.connect_closing(db) as c:
    routing=kb.create_task(c,title="Route a cross-component change",assignee="orchestrator")
    routing_run=kb.claim_task(c,routing).current_run_id
    request=dict(action="create_plan",title="Plan the retry",scope="Verify delivery after retry.")
    created=plan_action(routing,routing_run,**request)
    assert created.get("ok"),created
    routed_plan=created["receipt"]["plan_card"]
    yes("Routing tool creates one dependent plan even if the request is retried",
        plan_action(routing,routing_run,**request)["receipt"]["plan_card"]==routed_plan
        and kb.claim_task(c,routed_plan) is None)
    assert kb.complete_task(c,routing,result="Routing complete.",expected_run_id=routing_run)
    yes("Completing the routing card releases the plan to its author",kb.claim_task(c,routed_plan,expect_assignee="planner") is not None)
    api._runtime.require_board_reviews(c)
    create={"title":"Review a recovery plan","body":"A repeated job must reuse the stored result.",
            "template":"plan","assignee":"plan-author","plan_reviewer":"plan-reader"}
    yes("A plan author cannot be its reviewer",client.post("/tasks",json={**create,"plan_reviewer":"plan-author"}).status_code==400)
    made=client.post("/tasks",json=create)
    assert made.status_code==200,made.text
    plan_id=made.json()["task"]["id"]
    children=[kb.create_task(c,title="Implement "+str(i),assignee="runner",parents=[plan_id]) for i in range(2)]
    def claimed():
        return kb.claim_task(c,plan_id,expect_assignee="plan-author").current_run_id
    def reviewed():
        return kb.claim_review_task(c,plan_id,expect_assignee="plan-reader").current_run_id
    first=claimed()
    yes("An unapproved plan holds both implementation cards",all(kb.claim_task(c,ch) is None for ch in children))
    rejects("Archiving an unfinished plan cannot release workers",lambda:c.execute("UPDATE tasks SET status='archived' WHERE id=?",(plan_id,)),"approve")
    v1=plan_action(plan_id,first,action="submit_plan",plan="Check the stored status after redelivery.")
    yes("Planner submits version one to the independent review lane",v1.get("receipt")=={"revision":1,"status":"review"})
    reader=reviewed()
    yes("Former planner claim cannot approve", "error" in plan_action(plan_id,first,action="approve_plan",revision=1,proof="ok"))
    finding="Show that redelivery makes zero paid calls."
    with patch.dict(os.environ,{"HERMES_KANBAN_TASK":plan_id,"HERMES_KANBAN_RUN_ID":str(reader)}):
        challenge=json.loads(native_tools._handle_request_changes({"reason":finding}))
    assert kb.get_task(c,plan_id).assignee=="plan-author",challenge
    second=claimed()
    plan_module=api._wb.module("plans")
    yes("A challenge returns its concrete finding to the planner and keeps children waiting",
        finding in plan_module.context(c,plan_id,second,"plan-author") and all(kb.claim_task(c,ch) is None for ch in children))
    draft="Replay delivery through the worker. Count paid calls and verify the published result."
    assert plan_action(plan_id,second,action="submit_plan",plan=draft)["ok"]
    reader=reviewed()
    ctx=plan_module.context(c,plan_id,reader,"plan-reader")
    yes("Fresh re-review receives the new revision, challenge and independent review question",
        all(s in ctx for s in (draft,finding,"revision 2","Could every proposed check pass")))
    yes("Stale revision approval is refused","error" in plan_action(plan_id,reader,action="approve_plan",revision=1,proof="Wrong revision"))
    rejects("Direct completion on an active plan review requires approval",lambda:kb.complete_task(c,plan_id,result=draft,expected_run_id=reader),"approve_plan")
    approved=plan_action(plan_id,reader,action="approve_plan",revision=2,proof="The replay asserts the observable side effect.")
    yes("Reviewed plan completes under the board-wide review policy",approved.get("ok") and kb.get_task(c,plan_id).result==draft)
    history=client.get("/workbench/plans/"+plan_id).json()
    yes("Both revisions, the challenge and the approval appear in the plan history",
        history["status"]=="done" and [e["revision"] for e in history["history"]]==[1,1,2,2]
        and history["history"][1]["text"]==finding)
    yes("Both workers can claim the approved revision independently",all(kb.claim_task(c,ch) and
        plan_module.approved_parents(c,ch)==[{"task":plan_id,"revision":2,"plan":draft}] for ch in children))
    rejects("Approved scope is frozen until reopened",lambda:c.execute("UPDATE tasks SET body='other' WHERE id=?",(plan_id,)),"planner")
    reopened=client.patch("/tasks/"+plan_id,json={"status":"ready"})
    assert reopened.status_code==200,reopened.text
    yes("Reopening restores planner ownership and retracts active descendant claims",
        kb.get_task(c,plan_id).assignee=="plan-author" and all(kb.get_task(c,ch).status=="todo" for ch in children)
        and not plan_module.state(c,plan_id)["approved_run"])
    assert client.patch("/tasks/"+plan_id,json={"body":"Recovery must publish the saved result exactly once."}).status_code==200
    third=claimed()
    updated="Replay the handler twice and count successful publications."
    assert plan_action(plan_id,third,action="submit_plan",plan=updated)["ok"]
    reader=reviewed()
    yes("Changed acceptance criteria require approval of a new revision",
        "error" in plan_action(plan_id,reader,action="approve_plan",revision=2,proof="Old scope")
        and plan_action(plan_id,reader,action="approve_plan",revision=3,proof="Counts the final publication.")["ok"]
        and all(plan_module.approved_parents(c,ch)[0]["plan"]==updated for ch in children))
print(json.dumps({"checks":checks,"board_benchmark":bench}))
