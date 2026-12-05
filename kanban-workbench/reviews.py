"""Review records live on the card. Repository inspection never writes to the forge."""
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from uuid import uuid4
from contextlib import nullcontext

from hermes_cli import kanban_db as kb


def latest(conn, task, kind):
    row = conn.execute(
        "SELECT id, payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id DESC LIMIT 1",
        (task, kind),
    ).fetchone()
    return (row[0], json.loads(row[1])) if row else (None, {})

class PublicRegression(ValueError):
    """An executable check failed on a revision accepted at handoff."""


def fingerprint(evidence):
    return {key: evidence.get(key) for key in (
        "kind", "repository", "path", "number", "head", "base", "base_branch", "branch",
    )}

def inspector(conn,task,forges):
    _,binding=latest(conn,task,"workbench_repository")
    if not binding.get("github"):
        return forges.inspect_target
    def inspect(target,number,branch=None):
        if target!=binding["target"]:
            raise ValueError("Select the bound GitHub repository.")
        return forges.github_state(binding,number or binding.get("number"))
    return inspect


def public_contract(cfg,body=""):
    cases=cfg.get("public_checks",[])
    if not isinstance(cases,list) or len(cases)>16:
        raise ValueError("Choose up to 16 registered public checks.")
    names=set()
    for case in cases:
        if not isinstance(case,dict):
            raise ValueError("Invalid public check.")
        name,image,argv=(case.get(k) for k in ("name","image","argv"))
        if not isinstance(name,str) or not name.strip() or len(name)>160 or name in names:
            raise ValueError("Each public check needs a unique name.")
        if not isinstance(image,str) or not re.fullmatch(r"(?:sha256:|[\w./:-]+@sha256:)[a-f0-9]{64}",image):
            raise ValueError("Pin the installed public-check container image by digest.")
        if not isinstance(argv,list) or not argv or not all(isinstance(s,str) and s and "\0" not in s for s in argv):
            raise ValueError("Public checks need an argv list.")
        names.add(name)
    if cases and cfg.get("kind")=="forgejo" and not cfg.get("checkout"):
        raise ValueError("Public checks require a local checkout containing the Forgejo candidate.")
    blocks=re.findall(r"(?ms)^\x60{3}workbench-cases[ \t]*\r?\n(.*?)^\x60{3}[ \t]*\r?$",body or "")
    if cfg.get("require_public_cases") and (not cases or len(blocks)!=1):
        raise ValueError("This repository requires registered public checks and one planner-authored workbench-cases block.")
    if blocks:
        if not cases or len(blocks)!=1 or len(blocks[0].encode("utf8"))>32768:
            raise ValueError("Supply one public case map of up to 32 KiB for registered checks.")
        data=json.loads(blocks[0])
        if not isinstance(data,dict) or not data or data.keys()-names or any(not isinstance(v,list) or not v for v in data.values()):
            raise ValueError("Map each public check name to a nonempty list of cases.")
        cases=[{**c,"cases":data[c["name"]]} if c["name"] in data else dict(c) for c in cases]
    return cases


def run_public(repo,sha,cases):
    """Run the operator's public suite against a read-only export of the pinned commit."""
    from hermes_cli._subprocess_compat import noninteractive_repo_git_env
    if not repo or not Path(repo).is_absolute() or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}",sha):
        raise ValueError("Public checks need the exact commit in a registered checkout.")
    env=noninteractive_repo_git_env(repo)
    if env is None:
        raise ValueError("Unable to read the configured checkout.")
    env["GIT_NO_LAZY_FETCH"]="1"
    with TemporaryDirectory(prefix="workbench-public-") as folder:
        archive=Path(folder)/"candidate.tar"
        try:
            subprocess.run(["git","--no-optional-locks","-C",str(repo),"archive","--format=tar","-o",str(archive),sha],
                           check=True,capture_output=True,env=env,timeout=30)
            for case in cases:
                container="wb-public-"+uuid4().hex
                cmd=["docker","run","--rm","--name",container,"--pull=never","--network=none","--read-only",
                     "--tmpfs","/tmp:rw,exec,size=512m","--memory=1g","--cpus=2","--pids-limit=128",
                     "--cap-drop=ALL","--security-opt=no-new-privileges","--user","65534:65534","-e","HOME=/tmp",
                     "--mount",f"type=bind,source={archive},target=/candidate.tar,readonly","--entrypoint","/bin/sh",
                     case["image"],"-ec",'mkdir /tmp/src && cd /tmp/src && tar -xf /candidate.tar && exec "$@"',
                     "public-check",*case["argv"]]
                if "cases" in case:
                    data=Path(folder)/"public-cases.json"
                    data.write_text(json.dumps(case["cases"]),encoding="utf8")
                    at=cmd.index("--entrypoint")
                    cmd[at:at]=["--mount",f"type=bind,source={data},target=/public-cases.json,readonly",
                                "-e","WORKBENCH_PUBLIC_CASES=/public-cases.json"]
                with TemporaryFile() as output:
                    try:
                        proc=subprocess.run(cmd,stdout=output,stderr=subprocess.STDOUT,timeout=180)
                    except subprocess.TimeoutExpired:
                        subprocess.run(["docker","rm","-f",container],capture_output=True,timeout=15)
                        raise
                    if proc.returncode in (125,126,127):
                        raise ValueError("Public check could not start. Verify the installed image and command.")
                    if proc.returncode:
                        output.seek(max(0,output.tell()-1600))
                        return case["name"],output.read(1600).decode(errors="replace")
        except (OSError,subprocess.SubprocessError) as exc:
            raise ValueError("The local public-check runner or candidate is unavailable.") from exc
    return None,""


def execute_public(conn,task,evidence):
    _,binding=latest(conn,task,"workbench_repository")
    cases=binding.get("public_checks",[])
    if not cases:
        return None
    repo=evidence.get("path") or binding.get("checkout")
    failed,tail=run_public(repo,evidence["head"],cases)
    return {"head":evidence["head"],"checks":{c["name"]:"pass" for c in cases} if not failed else {failed:"fail"},
            "failed":failed,"output":tail}


def route_failure(conn,task,result,check_owner):
    reason=f"Public check {result['failed']} failed on {result['head'][:12]}."
    waiting=None
    with kb.write_txn(conn):
        run=check_owner() if check_owner else None
        row=kb.get_task(conn,task)
        _,previous=latest(conn,task,"workbench_public_failure")
        repeated=previous.get("failed")==result["failed"]
        same=previous.get("run")==run and previous.get("head")==result["head"] and repeated
        if same:
            waiting=previous.get("park")
        if run and row.current_run_id==run and repeated and not same:
            _,binding=latest(conn,task,"workbench_repository")
            total=1+conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='workbench_public_failure'",(task,)).fetchone()[0]
            if total>=int(row.max_retries or 3):
                waiting="needs_input"
            else:
                parent=kb.create_task(conn,title="Replan "+task,body=f"{reason}\n{result['output']}\n\n{row.body or ''}",
                    assignee=binding.get("planner") or "planner",created_by="workbench",idempotency_key=f"wb-replan-{task}-{run}-{result['head']}")
                kb._link(conn,parent,task)
                kb._append_event(conn,task,"linked",{"parent":parent,"child":task})
                waiting="dependency"
        if not same:
            kb._append_event(conn,task,"workbench_public_failure",{**result,"run":run,"park":waiting},run_id=run)
    if waiting:
        kb.block_task(conn,task,reason=reason,kind=waiting,expected_run_id=run)
    raise ValueError(reason+" "+result["output"])


def handoff(conn, task, target, number, reviewer, evidence, enroll, check_owner=None, hold_group=None,forges=None):
    reviewer = reviewer.strip()
    if not reviewer or not evidence.get("base"):
        raise ValueError("A named reviewer and a configured comparison base are required.")
    if evidence.get("state", "open") != "open":
        raise ValueError("This pull request is already closed.")
    public=execute_public(conn,task,evidence)
    if public and public["failed"]:
        route_failure(conn,task,public,check_owner)
    record = dict(target=target, number=number, reviewer=reviewer, revision=fingerprint(evidence),
                  checks={name:item.get("state") for name,item in evidence.get("checks",{}).items()})
    if public:
        record["public"]=public
        record["checks"].update({"public/"+k:v for k,v in public["checks"].items()})
    if forges:
        _,binding=latest(conn,task,"workbench_repository")
        try:
            record["diff_bytes"]=forges.revision_diff(target,evidence["base"],evidence["head"],binding.get("checkout") or evidence.get("path"))["diff_bytes"]
        except ValueError:
            record["diff_bytes"]=None
    with kb.write_txn(conn):
        if check_owner:
            record["submitted_run"] = check_owner()
        enroll(conn)
        if hold_group:
            hold_group(conn,task)
        kb._append_event(conn, task, "workbench_handoff", record)
    return record


def verify(conn, task, inspect, *, proof=None, reviewer=None, expected_head=None, check_owner=None, rerun=False):
    handoff_id, handoff = latest(conn, task, "workbench_handoff")
    if not handoff:
        raise ValueError("Record the reviewer handoff first.")
    evidence = inspect(handoff["target"], handoff["number"], branch=handoff["revision"]["branch"])
    if fingerprint(evidence) != handoff["revision"]:
        raise ValueError("The reviewed revision or target changed. Record a fresh handoff.")
    if evidence["kind"] in ("forgejo","github"):
        if evidence["state"] != "open" or evidence["mergeable"] is not True or not evidence["configured_checks_pass"] or evidence.get("includes_base") is False:
            raise ValueError("Review requires an open, mergeable PR with passing named checks.")
    elif evidence["dirty"] or not evidence["includes_base"]:
        raise ValueError("Review requires a clean Git revision containing the chosen base.")
    if rerun and handoff.get("public"):
        public=execute_public(conn,task,evidence)
        if public != handoff["public"]:
            raise PublicRegression("Public checks no longer pass on the submitted revision. "+(public or {}).get("output",""))
        if fingerprint(inspect(handoff["target"],handoff["number"],branch=handoff["revision"]["branch"]))!=fingerprint(evidence):
            raise ValueError("Candidate changed during public verification.")
    with kb.write_txn(conn) if proof is not None else nullcontext():
        if latest(conn, task, "workbench_handoff")[0] != handoff_id:
            raise ValueError("The reviewer handoff changed. Refresh the card.")
        if proof is None:
            pass_id, passed = latest(conn, task, "workbench_review_pass")
            change_id, _ = latest(conn, task, "changes_requested")
            if passed.get("handoff_id") != handoff_id or (change_id or 0) > handoff_id:
                raise ValueError("The assigned review still needs evidence.")
            return passed
        if (latest(conn,task,"changes_requested")[0] or 0) > handoff_id:
            raise ValueError("Changes were requested after this handoff. Submit the candidate again.")
        if not proof.strip() or expected_head != evidence["head"] or reviewer.strip() != handoff["reviewer"]:
            raise ValueError("Supply the assigned reviewer, the reviewed head, and pasted verification output.")
        record = dict(handoff_id=handoff_id, reviewer=reviewer.strip(), head=expected_head, proof=proof.strip())
        if check_owner:
            record["review_run"] = check_owner()
        kb._append_event(conn, task, "workbench_review_pass", record)
        return record


def compare(conn, task, forges):
    rows = conn.execute("""SELECT id,payload FROM task_events WHERE task_id=? AND kind='workbench_handoff'
                        ORDER BY id DESC LIMIT 2""",(task,)).fetchall()
    if not rows:
        raise ValueError("Record a reviewer handoff first.")
    current = json.loads(rows[0][1])
    result = {"current":current,"previous":None,"finding":None,"same_commit":None,"patch":None,"changed_checks":None}
    if len(rows) < 2:
        return result
    previous = json.loads(rows[1][1])
    result["previous"] = previous
    finding = conn.execute("""SELECT payload FROM task_events WHERE task_id=? AND id>? AND id<=?
                           AND kind='changes_requested' ORDER BY id DESC LIMIT 1""",(task,rows[1][0],rows[0][0])).fetchone()
    if finding:
        result["finding"] = json.loads(finding[0]).get("reason")
    a,b = previous["revision"],current["revision"]
    if previous["target"]!=current["target"] or any(a.get(k)!=b.get(k) for k in ("kind","number","repository","branch","base_branch")):
        result["unavailable"] = "The target changed. Review the full candidate."
        return result
    result["same_commit"] = a["head"]==b["head"]
    result["base_changed"] = a["base"]!=b["base"]
    if "checks" in previous and "checks" in current:
        old,new = previous["checks"],current["checks"]
        result["changed_checks"] = {k:[old.get(k),new.get(k)] for k in sorted(old.keys()|new.keys()) if old.get(k)!=new.get(k)}
    if result["same_commit"]:
        result["patch"] = ""
    else:
        try:
            _,binding=latest(conn,task,"workbench_repository")
            result.update(forges.revision_diff(current["target"],a["head"],b["head"],binding.get("checkout")))
        except ValueError as exc:
            result["unavailable"] = str(exc)
    return result
