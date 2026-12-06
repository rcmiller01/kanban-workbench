"""Two worker actions on the card and run actually owned by the dispatcher worker."""
import json

SCHEMA = {
    "name":"kanban_workbench_review",
    "description":"Use create_plan on a routing card when a task needs independent plan review. Use the returned plan_card as a parent of each implementation. For a plan, submit_plan hands a numbered revision to its reviewer and approve_plan completes it. Use kanban_request_changes to challenge it. For a bound repository, kanban_request_review records the handoff. Use handoff to select a target or PR explicitly. A reviewer must record a pass before kanban_complete. On a breaker notice, use retry_source after verifying the correction.",
    "parameters":{"type":"object","required":["action"],"properties":{
        "action":{"type":"string","enum":["handoff","compare","pass","create_plan","submit_plan","approve_plan","retry_source"]},
        "title":{"type":"string","description":"Plan card title for create_plan."},
        "scope":{"type":"string","description":"Public requirements for create_plan."},
        "planner":{"type":"string","description":"Plan author profile for create_plan. Defaults to planner."},
        "plan":{"type":"string","description":"Full proposal for submit_plan.","maxLength":32000},
        "revision":{"type":"integer","minimum":1,"description":"Plan revision reviewed for approve_plan."},
        "target":{"type":"string","description":"Registered repository for handoff."},
        "number":{"type":"integer","minimum":1,"description":"Forgejo PR number."},
        "reviewer":{"type":"string","description":"Receiving Hermes reviewer profile, for handoff."},
        "head":{"type":"string","description":"Full commit actually reviewed, for pass."},
        "proof":{"type":"string","description":"Evidence supporting plan approval, patch verification, or the correction verified before a recovery retry.","maxLength":16000},
    }},
}

def register(ctx, loader):
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    reviews, forges = loader.module("reviews"), loader.module("forges")

    def handle(args, **kwargs):
        try:
            task = kt._worker_guard("kanban_workbench_review", {})
            run = kt._worker_run_id(task)
            if not run:
                raise ValueError("This action needs the dispatcher's current worker run.")
            with kbc.connect_closing(kb.kanban_db_path()) as conn:
                action = args["action"]
                def owner():
                    row = conn.execute("""SELECT r.profile,t.assignee FROM tasks t JOIN task_runs r ON r.id=t.current_run_id
                        WHERE t.id=? AND r.task_id=t.id AND t.status='running' AND r.ended_at IS NULL AND r.id=?""",
                        (task,run)).fetchone()
                    if not row or not row[0] or row[0]!=row[1]:
                        raise ValueError("The current worker no longer owns this card.")
                    return row[0], kb._retry_status_for_run(conn,task,run)

                profile, lane = owner()
                def check_owner():
                    if owner() != (profile,lane):
                        raise ValueError("The worker assignment changed.")
                    return run

                if action=="retry_source":
                    result=loader.module("attention").retry_source(conn,task,run,args.get("proof"))
                elif action=="create_plan":
                    if lane!="ready":
                        raise ValueError("Create a plan from the routing lane.")
                    result=loader.module("plans").create_from_routing_card(conn,task,args,check_owner)
                elif action in ("submit_plan","approve_plan"):
                    result=loader.module("plans").act(conn,task,run,action,args)
                elif loader.module("plans").state(conn,task):
                    raise ValueError("Use the plan review actions for this card.")
                elif action=="handoff":
                    target, reviewer = args["target"], args["reviewer"].strip()
                    if lane!="ready" or reviewer==profile:
                        raise ValueError("A handoff must name a different reviewer from the implementation lane.")
                    _,binding=reviews.latest(conn,task,"workbench_repository")
                    if binding and target!=binding["target"]:
                        raise ValueError("Select the repository bound to this card.")
                    evidence=reviews.inspector(conn,task,forges)(target,args.get("number"),branch=binding.get("branch"))
                    if binding and binding["branch"]!=evidence["branch"]:
                        raise ValueError("The work branch differs from the registered branch.")
                    result=reviews.handoff(conn,task,target,args.get("number"),reviewer,evidence,
                                           loader.module("runtime").enroll,check_owner,loader.module("operations").hold_review_group,forges)
                elif action=="compare":
                    result=reviews.compare(conn,task,forges)
                elif action=="pass":
                    if lane!="review" or not isinstance(args.get("proof"),str) or not 0<len(args["proof"])<=16000:
                        raise ValueError("A passing review needs the active reviewer run and verification output.")
                    result=reviews.verify(conn,task,reviews.inspector(conn,task,forges),proof=args["proof"],reviewer=profile,
                                          expected_head=args.get("head"),check_owner=check_owner)
                else:
                    raise ValueError("Choose handoff, compare, or pass.")
                return json.dumps({"ok":True,"receipt":result})
        except (KeyError,ValueError,RuntimeError,kt._Reject) as exc:
            return json.dumps({"error":str(exc)})

    ctx.register_tool(name=SCHEMA["name"], toolset="kanban", schema=SCHEMA, handler=handle)
