"""Read-only evidence for operator-configured Git and Forgejo repositories."""
import json
from contextlib import contextmanager
import os
from pathlib import Path
import re
from fnmatch import fnmatchcase
import ssl
import subprocess
from urllib.parse import urlsplit
import httpx
from hermes_constants import get_default_hermes_root

def targets():
    path=Path(get_default_hermes_root())/"plugin-data"/"kanban-workbench"/"repositories.json"
    if not path.is_file(): return {}
    values=json.loads(path.read_text(encoding="utf8"))
    if not isinstance(values,dict): raise ValueError("Invalid repository inventory")
    return values

def git(repo,*args):
    from hermes_cli._subprocess_compat import noninteractive_repo_git_env
    env=noninteractive_repo_git_env(repo)
    if env is None:
        raise ValueError("Hermes could not prepare the configured Git checkout for inspection.")
    env["GIT_NO_LAZY_FETCH"]="1"
    proc=subprocess.run(["git","--no-optional-locks","-c","maintenance.auto=false","-c","core.fsmonitor=false","-C",str(repo),*args],
                        capture_output=True,timeout=15,env=env)
    if proc.returncode: raise ValueError("Git could not resolve the configured checkout or ref.")
    return proc.stdout.decode("utf8",errors="replace").strip()

def local_state(cfg, branch=None):
    repo=Path(cfg["path"]).expanduser()
    if not repo.is_absolute() or not repo.is_dir(): raise ValueError("Configured checkout is unavailable.")
    base=cfg.get("base")
    bare=git(repo,"rev-parse","--is-bare-repository")=="true"
    head_ref="HEAD"
    if branch:
        git(repo,"check-ref-format","refs/heads/"+branch)
        if bare:
            head_ref="refs/heads/"+branch
        else:
            listing=git(repo,"worktree","list","--porcelain","-z")
            candidates=[]
            for record in listing.split("\0\0"):
                fields=dict(item.split(" ",1) for item in record.split("\0") if " " in item)
                if fields.get("branch")=="refs/heads/"+branch:
                    candidates.append(Path(fields["worktree"]))
            if len(candidates)!=1: raise ValueError("The card branch needs one available Git worktree for review.")
            repo=candidates[0]
    result=dict(kind="git",head=git(repo,"rev-parse","--verify",head_ref+"^{commit}"),
                branch=branch or git(repo,"branch","--show-current"),bare=bare,
                dirty=None if bare else bool(git(repo,"status","--porcelain","--ignore-submodules=none")),path=str(repo))
    if base:
        if base.startswith("-"): raise ValueError("Invalid configured base")
        result["base"]=git(repo,"rev-parse","--verify",base+"^{commit}")
        result["merge_base"]=git(repo,"merge-base",result["head"],result["base"])
        result["includes_base"]=result["base"]==result["merge_base"]
    return result

def validate_workspace(cfg, workspace, branch):
    anchor=cfg.get("path") if cfg.get("kind")=="git" else cfg.get("checkout")
    if not anchor:
        raise ValueError("Configure a local checkout to launch worktree cards for this repository.")
    def common(path):
        root=Path(path).expanduser()
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("The configured checkout and requested workspace must exist.")
        return Path(git(root,"rev-parse","--path-format=absolute","--git-common-dir")).resolve()
    if common(anchor)!=common(workspace):
        raise ValueError("The selected worktree root belongs to a different repository.")
    if Path(git(workspace,"rev-parse","--show-toplevel")).resolve()!=Path(workspace).resolve():
        raise ValueError("Use a checkout root for the new card worktree.")
    git(workspace,"check-ref-format","refs/heads/"+branch)
    if branch in {"main","master",cfg.get("base_branch"),str(cfg.get("base","")).removeprefix("refs/heads/")} or any(
            fnmatchcase(branch,pattern) for pattern in cfg.get("protected_branches",[])):
        raise ValueError("Use a separate work branch.")
    return os.path.normcase(str(common(anchor)))

@contextmanager
def forge_reader(cfg,client=None):
    origin=cfg["origin"].rstrip("/")
    parsed=urlsplit(origin)
    if parsed.scheme not in ("http","https") or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Invalid configured forge origin.")
    repo=cfg["repository"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+",repo) or any(s in (".","..") for s in repo.split("/")):
        raise ValueError("Invalid repository name.")
    token=os.environ.get(cfg["token_env"],"") if cfg.get("token_env") else ""
    if cfg.get("token_env") and not token: raise ValueError("The configured Forgejo token is unavailable.")
    if token and parsed.scheme!="https": raise ValueError("A credentialed forge requires HTTPS.")
    client_owned=client is None
    if client_owned:
        verify=ssl.create_default_context(cafile=cfg["ca_file"]) if cfg.get("ca_file") else True
        client=httpx.Client(timeout=12,follow_redirects=False,trust_env=False,verify=verify)
    def get(endpoint):
        try:
            response=client.get(origin+"/api/v1/repos/"+repo+"/"+endpoint,headers={"Authorization":"token "+token} if token else {})
        except httpx.RequestError as exc:
            raise ValueError("Forgejo is unavailable. Retry after connectivity is restored.") from exc
        if response.status_code!=200: raise ValueError(f"Forge returned HTTP {response.status_code}.")
        return response.json()
    try:
        yield get, origin+"/"+repo
    finally:
        if client_owned: client.close()


def matches_open_work(pr,repository,branch,fix_key):
    head=pr.get("head") or {}
    from_repo=str((head.get("repo") or {}).get("full_name","")).casefold()
    keys=re.findall(r"(?im)^Workbench-Fix:[ \t]*([^\r\n]+)",pr.get("body") or "")
    return ((head.get("ref")==branch and from_repo==repository.casefold()) or
            any(k.strip().casefold()==fix_key.strip().casefold() for k in keys))

def check_github_prs(contract,branch,fix_key,assignee):
    from hermes_cli import kanban_pr_acceptance as native
    validated=native.validate_contract(contract)
    match=native._PR.fullmatch(validated)
    repository=match[1] if match else validated
    if not native._REPO.fullmatch(repository) or set(repository.split("/")) & {".",".."}:
        raise ValueError("Invalid GitHub repository.")
    own=int(match[2]) if match else None
    profile=native._assignee_profile_home(assignee)
    for page in range(1,101):
        try:
            batch=native._api(f"repos/{repository}/pulls?state=open&per_page=100&page={page}",profile_home=profile)
        except (RuntimeError,OSError,subprocess.SubprocessError) as exc:
            raise ValueError("Could not read open PRs with the assigned GitHub profile.") from exc
        if not isinstance(batch,list): raise ValueError("Malformed GitHub PR list.")
        for pr in batch:
            number=int(pr["number"])
            if number!=own and matches_open_work(pr,repository,branch,fix_key):
                raise ValueError(f"An open GitHub PR already owns this branch or fix key: #{number}.")
        if len(batch)<100: return
    raise ValueError("Too many open PR pages to verify.")

def check_open_prs(cfg,branch,fix_key,client=None):
    """Match explicit branch ownership or a Workbench fix key in an open PR."""
    with forge_reader(cfg,client) as (get,_):
        seen=set()
        for page in range(1,101):
            batch=get(f"pulls?state=open&limit=50&page={page}")
            if not isinstance(batch,list): raise ValueError("Malformed Forgejo PR list.")
            if not batch: return
            for pr in batch:
                identifier=int(pr["number"])
                if identifier in seen: raise ValueError("Forgejo PR list changed during pagination. Retry.")
                seen.add(identifier)
                if matches_open_work(pr,cfg["repository"],branch,fix_key):
                    raise ValueError(f"An open Forgejo PR already owns this branch or fix key: #{identifier}.")
        raise ValueError("Too many open PR pages to verify.")

def respawn_sources():
    return {cfg["origin"].rstrip("/")+"/"+cfg["repository"]+"/pulls/":cfg for cfg in targets().values() if cfg.get("kind")=="forgejo"}

def respawn_state(cfg,number):
    with forge_reader(cfg) as (get,_):
        pr=get(f"pulls/{number}")
        if pr.get("state")=="closed":
            return "MERGED" if pr.get("merged") is True else "CLOSED"
        return "OPEN" if pr.get("state")=="open" else "UNKNOWN"


def forge_state(cfg, number, client=None):
    if not isinstance(number,int) or number<1: raise ValueError("Positive PR number required.")
    with forge_reader(cfg,client) as (get,identity):
        pr=get(f"pulls/{number}")
        sha=pr["head"]["sha"]; base=pr["base"]["sha"]
        if not all(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})",v or "") for v in (sha,base)): raise ValueError("Missing PR commit.")
        totals={}; seen=set()
        for page in range(1,101):
            batch=get(f"commits/{sha}/statuses?limit=50&page={page}")
            if not isinstance(batch,list): raise ValueError("Malformed status response.")
            if not batch: break
            incoming={int(v["id"]) for v in batch}
            if incoming & seen: raise ValueError("Incomplete or unstable status pagination.")
            seen.update(incoming)
            for v in batch:
                ctx=v.get("context")
                if ctx and (ctx not in totals or v["id"]>totals[ctx]["id"]):
                    totals[ctx]={"id":v["id"],"state":v.get("status",v.get("state"))}
        else: raise ValueError("Too many status pages to verify.")
        fresh=get(f"pulls/{number}")
        if any(fresh[k].get(f)!=pr[k].get(f) for k in ("head","base") for f in ("sha","ref")) or fresh["state"]!=pr["state"] or fresh.get("merged")!=pr.get("merged"):
            raise ValueError("PR changed during the read; refresh evidence.")
        required=cfg.get("required_checks") or []
        if not isinstance(required,list) or not all(isinstance(n,str) and n.strip() for n in required):
            raise ValueError("required_checks must be a list of nonempty context names.")
        if cfg.get("base_branch") and fresh["base"]["ref"]!=cfg["base_branch"]:
            raise ValueError("The PR targets a different base branch than configured.")
        return dict(kind="forgejo",repository=identity,number=number,head=sha,base=base,base_branch=pr["base"]["ref"],
                    branch=pr["head"]["ref"],state="merged" if fresh.get("merged") else fresh["state"],
                    mergeable=fresh.get("mergeable"),required=required,checks=totals,
                    configured_checks_pass=bool(required) and all(totals.get(n,{}).get("state")=="success" for n in required))

def inspect_target(name,number=None,branch=None):
    cfg=targets().get(name)
    if not cfg: raise ValueError("Unknown repository. Register it in the local inventory.")
    if cfg.get("kind")=="git": return local_state(cfg,branch)
    if cfg.get("kind")=="forgejo":
        state=forge_state(cfg,number)
        if cfg.get("checkout") and state["state"]=="open":
            state["includes_base"]=git(cfg["checkout"],"merge-base",state["base"],state["head"])==state["base"]
        return state
    raise ValueError("Unsupported repository kind.")

def github_state(binding,number):
    from hermes_cli import kanban_pr_acceptance as native
    repo=binding["github"]
    if not native._REPO.fullmatch(repo) or type(number) is not int or number<1 or binding.get("number") not in (None,number):
        raise ValueError("Supply the PR number covered by the registered GitHub contract.")
    profile=binding.get("profile")
    endpoint=f"repos/{repo}/pulls/{number}"
    try:
        home=native._assignee_profile_home(profile)
        pr=native._api(endpoint,profile_home=home)
        receipt=native.collect_acceptance(repo,f"https://github.com/{repo}/pull/{number}",assignee=profile)
        fresh=native._api(endpoint,profile_home=home)
    except (RuntimeError,OSError,subprocess.SubprocessError) as exc:
        raise ValueError("Unable to inspect the registered GitHub PR.") from exc
    if any(pr[k].get(f)!=fresh[k].get(f) for k in ("base","head") for f in ("sha","ref")) or receipt["head_sha"]!=fresh["head"]["sha"]:
        raise ValueError("GitHub PR moved or evidence was unavailable. Refresh the handoff.")
    head,base=fresh["head"]["sha"],fresh["base"]["sha"]
    if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}",v or "") for v in (head,base)):
        raise ValueError("Missing GitHub revisions.")
    return dict(kind="github",repository=repo,number=number,branch=fresh["head"]["ref"],base_branch=fresh["base"]["ref"],
                state="merged" if fresh.get("merged") else fresh["state"],head=head,base=base,mergeable=fresh.get("mergeable"),
                includes_base=git(binding["checkout"],"merge-base",base,head)==base,
                checks={row["name"]:{"state":row["classification"]} for row in receipt["checks"]},
                configured_checks_pass=receipt["ok"])

def revision_diff(target,old,new,checkout=None):
    from tempfile import TemporaryFile
    from hermes_cli._subprocess_compat import noninteractive_repo_git_env
    cfg = targets().get(target) or {}
    repo = checkout or (cfg.get("path") if cfg.get("kind")=="git" else cfg.get("checkout"))
    if not repo or not Path(repo).is_absolute() or not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}",v or "") for v in (old,new)):
        raise ValueError("A registered local checkout containing both commits is required for the diff.")
    env = noninteractive_repo_git_env(repo)
    if env is None:
        raise ValueError("Local checkout unavailable.")
    env["GIT_NO_LAZY_FETCH"]="1"
    with TemporaryFile() as out:
        try:
            proc = subprocess.run(["git","--no-optional-locks","-C",str(repo),"diff","--no-ext-diff","--no-textconv",
                                   "--no-color",old,new,"--"],stdout=out,stderr=subprocess.DEVNULL,env=env,timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("The local diff is unavailable.") from exc
        if proc.returncode:
            raise ValueError("The local checkout does not contain both reviewed commits.")
        size=out.tell()
        out.seek(0)
        data = out.read(32769)
    return {"patch":data[:32768].decode("utf8",errors="replace"),"truncated":len(data)>32768,"diff_bytes":size}
