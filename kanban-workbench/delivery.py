"""Guard the common publish actions issued through an enrolled delivery worker."""
import re
import shlex

_structured=re.compile(r"(?:^|_)(?:merge_pull_request|merge_pr|pull_request_merge|git_push)$")
_shells={"terminal","shell","bash","exec_command"}

def applies(tool):
    name=tool.casefold().replace("-","_")
    return name in _shells or bool(_structured.search(name))

def check(tool,args,branch):
    name=tool.casefold().replace("-","_")
    if _structured.search(name):
        return "This delivery worker submits a PR. Publish the assigned branch explicitly and leave merging to the repository owner."
    if name not in _shells:
        return
    command=args.get("command") or args.get("cmd")
    if not isinstance(command,str): return
    # Only inspect direct CLI segments. The forge remains the authority for all clients.
    for segment in re.split(r"[;&|\r\n]+",command):
        try: words=shlex.split(segment,comments=False)
        except ValueError: continue
        if not words: continue
        client=words[0].replace("\\","/").split("/")[-1].lower().removesuffix(".exe")
        if client in ("gh","tea","fj","forgejo") and "merge" in words[1:] and any(w in words for w in ("pr","prs","pull","pulls")):
            return "Merging a pull request is outside this card's delivery contract."
        if client!="git" or "push" not in words[1:]: continue
        args_after=words[words.index("push")+1:]
        flags={"-u","--set-upstream","--porcelain","--verbose","--dry-run"}
        args_after=[w for w in args_after if w not in flags]
        permitted={branch,"refs/heads/"+branch,"HEAD:"+branch,"HEAD:refs/heads/"+branch,
                   branch+":"+branch,"refs/heads/"+branch+":refs/heads/"+branch}
        if len(args_after)!=2 or args_after[0].startswith("-") or args_after[1] not in permitted:
            return "Specify the remote and the card's assigned destination branch: "+branch
