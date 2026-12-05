"""Quota forecasts and calibration. Reads Hermes' usage API and native session receipts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import statistics
import subprocess
import time

from hermes_constants import get_default_hermes_root
import hermes_yaml as yaml

HERE = Path(__file__).resolve().parent
FRONTIER = {"orchestrator","planner","reviewer"}
PROVIDERS = {"openai-codex","anthropic","openrouter"}

def home():
    return Path(get_default_hermes_root())

def store():
    directory=home()/"plugin-data"/"kanban-workbench"
    directory.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(directory/"forecasts.sqlite",timeout=10,isolation_level=None)
    c.row_factory=sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS forecasts(id TEXT PRIMARY KEY, db TEXT NOT NULL,
      created REAL NOT NULL, payload TEXT NOT NULL, root TEXT, finish REAL, observation TEXT);
    CREATE INDEX IF NOT EXISTS pending_jobs ON forecasts(db,finish,root);
    """)
    return c

def profile_model(profile):
    if profile not in FRONTIER:
        profile="reviewer"
    cfg=yaml.safe_load((home()/"profiles"/profile/"config.yaml").read_text(encoding="utf-8"))
    model=cfg.get("model") or {}
    return model.get("provider",""),model.get("default","")

def effort_signature(roles):
    signature={}
    for role in sorted(roles):
        path=home()/"profiles"/role/"config.yaml"
        cfg=yaml.safe_load(path.read_text(encoding="utf8")) if path.is_file() else {}
        cfg=cfg or {}
        agent=cfg.get("agent") or {}
        model=cfg.get("model") or {}
        signature[role]=agent.get("reasoning_effort") or model.get("reasoning_effort") or "provider default"
    return signature

def usage(profile,provider):
    exe=(home()/"bin"/("hermes.exe" if os.name=="nt" else "hermes"))
    if not exe.is_file():
        exe=shutil.which("hermes") or str(exe)
    try:
        reply=subprocess.run([str(exe),"-p",profile,"usage","--provider",provider,"--json"],
                             capture_output=True,text=True,encoding="utf8",timeout=23)
        raw=json.loads(reply.stdout)
        if reply.returncode or raw.get("unavailable_reason"):
            raise ValueError()
        windows={}
        dollars=[]
        for w in raw.get("windows") or []:
            pct=w.get("used_percent")
            if isinstance(pct,(float,int)) and 0<=pct<=100:
                windows[w["label"]]={"used":pct,"reset":w.get("resets_at")}
            m=re.search(r"\$([\d,.]+) of \$[\d,.]+ remaining",w.get("detail") or "")
            if m:
                dollars.append(float(m[1].replace(",","")))
        for detail in raw.get("details") or []:
            m=re.search(r"Credits balance:\s*\$([\d,.]+)",detail)
            if m:
                dollars.append(float(m[1].replace(",","")))
        return {"available":True,"plan":raw.get("plan"),"windows":windows,
                "usd":min(dollars) if dollars else None,"as_of":raw.get("fetched_at")}
    except (ValueError,OSError,subprocess.TimeoutExpired,TypeError,KeyError):
        return {"available":False,"windows":{},"usd":None}

def model_name(model):
    return str(model or "").split("/")[-1].lower()

def quantile(xs,q):
    xs=sorted(xs)
    pos=q*(len(xs)-1)
    lo=int(pos)
    return xs[lo]+(xs[math.ceil(pos)]-xs[lo])*(pos-lo)

def estimate(xs,n):
    return [round(quantile(xs,q)*n,4) for q in (.2,.8)] if len(xs)>=3 else None

def pool_key(profile,provider):
    path=home()/"plugin-data"/"kanban-workbench"/"allowance-pools.json"
    config=json.loads(path.read_text(encoding="utf8")) if path.is_file() else {}
    return (config.get(provider) or {}).get(profile)

def preview(board_db,units,role="team",primary=None,model=None,exclusive=False,deadline=None):
    if not 1<=units<=500 or role not in FRONTIER|{"team"}:
        raise ValueError("Choose 1–500 comparable work items and a valid role.")
    profile=role if role in FRONTIER else "reviewer"
    due=None
    if deadline:
        point=datetime.fromisoformat(deadline.replace("Z","+00:00"))
        if not point.tzinfo or point.timestamp()<=time.time():
            raise ValueError("Choose a future deadline with a timezone.")
        due=point.timestamp()
    current,configured_model=profile_model(profile)
    primary=primary or current
    model=model or configured_model
    if primary not in PROVIDERS:
        raise ValueError("This provider does not expose a supported forecast here.")
    short=model_name(model)
    efforts=effort_signature(FRONTIER if role=="team" else [role])
    subscription="anthropic" if short.startswith("claude") else "openai-codex" if short.startswith(("gpt","o1","o3","o4","codex")) else None
    other=subscription if primary=="openrouter" else "openrouter"
    # A different vendor's subscription needs its own current model; never price different models as identical.
    providers=[primary]+([other] if other and other!=primary else [])
    with ThreadPoolExecutor(max_workers=2) as pool:
        snapshots=dict(zip(providers,pool.map(lambda p:usage(profile,p),providers)))
    seed=json.loads((HERE/"reference-costs.json").read_text())
    seed_values=[r[role] for r in seed["items"] if role in r] if model_name(model)==seed["model"] else []
    with closing(store()) as c:
        history=[]
        for row in c.execute("SELECT payload,observation FROM forecasts WHERE db=? AND observation IS NOT NULL",(str(board_db),)):
            sample=json.loads(row[0])
            if sample["role"]==role and model_name(sample["model"])==model_name(model) and sample["profile"]==profile and sample.get("efforts")==efforts:
                history.append((sample,json.loads(row[1])))
        routes=[]
        for p in providers:
            snap=snapshots[p]
            line={"provider":p,"available":snap["available"],"plan":snap.get("plan"),"windows":[],"as_of":snap.get("as_of")}
            if p=="openrouter":
                observations=[o["usd_per_item"] for s,o in history if s["primary"]==p and o.get("usd_per_item") is not None]
                xs=observations if len(observations)>=3 else seed_values+observations
                line.update(unit="USD",remaining=snap["usd"],range=estimate(xs,units),samples=len(xs),
                            basis="completed live jobs" if len(observations)>=3 else "Quick10 reference and completed live jobs")
            else:
                for name,w in snap["windows"].items():
                    xs=[o["points"][name] for s,o in history if s["primary"]==p and o.get("plan")==snap.get("plan") and name in o.get("points",{})]
                    window=dict(label=name,remaining=100-w["used"],reset=w["reset"],range=estimate(xs,units),samples=len(xs))
                    durations=[o["seconds_per_item"] for s,o in history if s["primary"]==p and o.get("plan")==snap.get("plan")
                               and name in o.get("points",{}) and o.get("seconds_per_item")]
                    if len(durations)>=3 and window["range"] and window["range"][1]>0:
                        window["items_at_high_estimate"]=math.floor(window["remaining"]*units/window["range"][1])
                        try:
                            reset=datetime.fromisoformat(str(w["reset"]).replace("Z","+00:00"))
                            if reset.tzinfo:
                                seconds=max(0,reset.timestamp()-time.time())
                                window["items_before_reset"]=min(window["items_at_high_estimate"],math.floor(seconds/estimate(durations,1)[1]))
                        except (ValueError,TypeError):
                            pass
                    line["windows"].append(window)
            pace=[o["seconds_per_item"] for s,o in history if s["primary"]==p and o.get("seconds_per_item")
                  and (o.get("usd_per_item") is not None or o.get("points"))]
            line["seconds"]=estimate(pace,units) if len(pace)>=3 else None
            pool=pool_key(profile,p)
            line["pool"]=pool
            if pool:
                commitments={}
                for (raw,) in c.execute("SELECT payload FROM forecasts WHERE root IS NOT NULL AND finish IS NULL"):
                    active=json.loads(raw)
                    if active["primary"]!=p: continue
                    old=next((r for r in active["routes"] if r["provider"]==p and r.get("pool")==pool),None)
                    if not old: continue
                    if old.get("range"):
                        commitments["USD"]=commitments.get("USD",0)+old["range"][1]
                    for w in old.get("windows",[]):
                        if w.get("range") and w["reset"]:
                            key=(w["label"],w["reset"])
                            commitments[key]=commitments.get(key,0)+w["range"][1]
                if p=="openrouter": line["outstanding_forecast"]=commitments.get("USD",0)
                for w in line.get("windows",[]):
                    w["outstanding_forecast"]=commitments.get((w["label"],w["reset"]),0)
            if due and line["seconds"]:
                line["fits_deadline"]=time.time()+line["seconds"][1]<=due
                for w in line["windows"]:
                    try:
                        reset=datetime.fromisoformat(str(w["reset"]).replace("Z","+00:00"))
                        if reset.tzinfo: w["wait_fits_deadline"]=reset.timestamp()+line["seconds"][1]<=due
                    except ValueError: pass
            routes.append(line)
        stamp=time.time()
        key=secrets.token_urlsafe(18)
        payload=dict(units=units,role=role,profile=profile,primary=primary,model=model,exclusive=exclusive,
                     snapshots=snapshots,routes=routes,created=stamp,efforts=efforts,deadline=deadline)
        c.execute("DELETE FROM forecasts WHERE root IS NULL AND created<?",(stamp-86400,))
        c.execute("INSERT INTO forecasts(id,db,created,payload) VALUES(?,?,?,?)",(key,str(board_db),stamp,json.dumps(payload)))
        return {"quote":key,**{k:payload[k] for k in ("units","role","primary","model","routes","created")}}

def get_quote(c,db,key):
    r=c.execute("SELECT * FROM forecasts WHERE id=? AND db=?",(key,str(db))).fetchone()
    if not r or time.time()-r["created"]>300:
        raise ValueError("Budget preview expired. Refresh before launching.")
    return r,json.loads(r["payload"])

def bind(c,db,key,task):
    row,_=get_quote(c,db,key)
    if row["root"] not in (None,task):
        raise ValueError("This preview already launched a different card.")
    c.execute("UPDATE forecasts SET root=? WHERE id=?",(task,key))

def collect(db, now=None):
    """Learn once per closed job. No task text, conversations or credentials are retained."""
    now=now or time.time()
    with closing(store()) as ledger, closing(sqlite3.connect(Path(db).as_uri()+"?mode=ro",uri=True)) as board:
        board.row_factory=sqlite3.Row
        jobs=ledger.execute("SELECT * FROM forecasts WHERE db=? AND root IS NOT NULL AND finish IS NULL",(str(db),)).fetchall()
        for job in jobs:
            p=json.loads(job["payload"])
            # A job includes dependents created after its quote. Existing parent work is not attributable.
            tasks=board.execute("""WITH RECURSIVE job(id) AS (SELECT ? UNION
                SELECT l.child_id FROM task_links l JOIN job j ON j.id=l.parent_id
                JOIN tasks t ON t.id=l.child_id WHERE t.created_at>=?)
                SELECT t.* FROM tasks t JOIN job j ON t.id=j.id""",(job["root"],int(job["created"]))).fetchall()
            if not tasks or any(t["status"] not in ("done","archived") for t in tasks):
                continue
            ids=[t["id"] for t in tasks]
            marks=",".join("?" for _ in ids)
            mixed=ledger.execute(f"SELECT 1 FROM forecasts WHERE db=? AND id!=? AND root IN ({marks}) LIMIT 1",
                                 (str(db),job["id"],*ids)).fetchone()
            external_parent=board.execute(f"SELECT 1 FROM task_links WHERE child_id!=? AND child_id IN ({marks}) AND parent_id NOT IN ({marks}) LIMIT 1",
                                          (job["root"],*ids,*ids)).fetchone()
            runs=board.execute(f"SELECT * FROM task_runs WHERE task_id IN ({marks}) AND ended_at IS NOT NULL",ids).fetchall()
            completed=max((t["completed_at"] or 0 for t in tasks),default=0)
            if completed and now-completed<45:
                continue
            points={}; charges=[]; full=not mixed and not external_parent and all(t["completed_at"] for t in tasks); matched=0
            selected=FRONTIER if p["role"]=="team" else {p["role"]}
            if p.get("efforts")!=effort_signature(selected) or any(t["reasoning_effort"] and
                    t["reasoning_effort"]!=p.get("efforts",{}).get(t["assignee"]) for t in tasks if t["assignee"] in selected):
                full=False
            sessions=set()
            for run in runs:
                if run["profile"] not in selected: continue
                sid=json.loads(run["metadata"] or "{}").get("worker_session_id")
                path=home()/"profiles"/run["profile"]/"state.db"
                if not sid or not path.is_file() or (run["profile"],sid) in sessions:
                    full=False; continue
                sessions.add((run["profile"],sid))
                with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as state:
                    receipt=state.execute("SELECT billing_provider,model,actual_cost_usd FROM sessions WHERE id=?",(sid,)).fetchone()
                if not receipt or receipt[0]!=p["primary"] or model_name(receipt[1])!=model_name(p["model"]):
                    full=False; continue
                matched+=1
                if receipt[2] is not None: charges.append(receipt[2])
            overlap=board.execute(f"SELECT 1 FROM task_runs WHERE task_id NOT IN ({marks}) AND started_at<=? AND COALESCE(ended_at,?)>=? AND profile IN ('reviewer','planner','orchestrator') LIMIT 1",
                                  (*ids,now,now,job["created"])).fetchone()
            before=p["snapshots"][p["primary"]]
            if (p["primary"]!="openrouter" and matched and full and p["exclusive"] and not overlap and
                0<completed<=now and now-completed<=300 and all(t["completed_at"] for t in tasks)):
                after=usage(p["profile"],p["primary"])
                if after.get("plan")==before.get("plan"):
                    for label,w in before["windows"].items():
                        end=after["windows"].get(label) or {}
                        if w["reset"] and end.get("reset")==w["reset"] and end.get("used",0)>w["used"]:
                            points[label]=(end["used"]-w["used"])/p["units"]
            cost=sum(charges)/p["units"] if p["primary"]=="openrouter" and full and matched==len(charges) and matched else None
            ledger.execute("UPDATE forecasts SET finish=?,observation=? WHERE id=? AND finish IS NULL",
                           (now,json.dumps(dict(plan=before.get("plan"),points=points,usd_per_item=cost,
                               seconds_per_item=max(0,completed-job["created"])/p["units"])),job["id"]))
