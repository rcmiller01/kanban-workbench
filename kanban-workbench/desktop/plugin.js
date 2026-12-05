import {host,useValue,ROUTES_AREA,SIDEBAR_NAV_AREA} from '@hermes/plugin-sdk';
import {createElement as h,useState} from 'react';
function budgetText(q) {
  const lines = [];
  for (const r of q.routes) {
    lines.push((r.provider === q.primary ? "Primary · " : "Alternative · ") + r.provider);
    if (!r.available) lines.push("Account allowance unavailable.");
    function compare(label, remaining, range, dollars, samples, reset) {
      const fmt = x => dollars ? "$" + Number(x).toFixed(2) : Number(x).toFixed(1) + "%";
      let s = label + " · " + (remaining == null ? "remaining unknown" : fmt(remaining) + " remaining");
      if (range) {
        s += " · estimated use " + fmt(range[0]) + "–" + fmt(range[1]);
        if (remaining != null && range[0] > remaining) s += " · exceeds available allowance";
        else if (remaining != null && range[1] > remaining) s += " · may exceed available allowance";
        s += " (" + samples + " comparable observations)";
        if (remaining != null && range[1]>0) s += " · about "+Math.floor(remaining*q.units/range[1])+" items fit at the high estimate";
      } else s += " · forecast not yet calibrated (" + samples + " comparable observations)";
      return s + (reset ? " · resets " + new Date(reset).toLocaleString() : "");
    }
    if (r.unit === "USD") lines.push(compare("Credits / key limit", r.remaining, r.range, true, r.samples),r.basis);
    if (r.outstanding_forecast>0) lines.push("Other open jobs in "+r.pool+" have up to $"+r.outstanding_forecast.toFixed(2)+" in forecasts. Some of that spend may already be reflected in the balance.");
    for (const w of r.windows) {
      lines.push(compare(w.label,w.remaining,w.range,false,w.samples,w.reset));
      if (w.items_before_reset!=null) lines.push("Estimated items that fit before reset: "+w.items_before_reset);
      if(w.outstanding_forecast>0) lines.push("Other open jobs in "+r.pool+" have up to "+w.outstanding_forecast.toFixed(1)+" percentage points forecast in this window.");
      if(w.wait_fits_deadline!=null) lines.push(w.wait_fits_deadline?"Estimated pace allows a start after reset.":"At the estimated pace, starting after reset would miss the deadline.");
    }
    if(r.fits_deadline!=null) lines.push(r.fits_deadline?"Estimated duration fits the deadline.":"Estimated duration may exceed the deadline.");
    if (r.as_of) lines.push("Read " + new Date(r.as_of).toLocaleTimeString());
  }
  return lines.join("\n");
}

function Workbench({call, board, onCreated}) {
  const [units, setUnits]=useState("1"), [assignee,setAssignee]=useState("orchestrator");
  const [role,setRole]=useState("team"),[exclusive,setExclusive]=useState(false);
  const [quote,setQuote]=useState(null),[chosen,setChosen]=useState(""),[busy,setBusy]=useState(false);
  const [title,setTitle]=useState(""),[body,setBody]=useState(""),[notice,setNotice]=useState("");
  const [card,setCard]=useState(""),[at,setAt]=useState(""),[overview,setOverview]=useState(null);
  const [repos,setRepos]=useState([]),[repo,setRepo]=useState(""),[number,setNumber]=useState(""),[proof,setProof]=useState(null);
  const [reviewer,setReviewer]=useState(""),[head,setHead]=useState(""),[verification,setVerification]=useState("");
  const [pr,setPr]=useState(true),[contract,setContract]=useState(""),[branch,setBranch]=useState(""),[path,setPath]=useState(""),[fix,setFix]=useState("");
  const [activity,setActivity]=useState(null);
  const [deadline,setDeadline]=useState(""),[waitUntil,setWaitUntil]=useState("");
  const [targetKind,setTargetKind]=useState("Local Git or Forgejo");
  const [waitCard,setWaitCard]=useState("");
  const [reviewGroup,setReviewGroup]=useState("");
  const [isPlan,setIsPlan]=useState(false),[planReviewer,setPlanReviewer]=useState("reviewer");
  const btn=(txt,fn,disabled=false)=>h("button",{type:"button",onClick:fn,disabled:busy||disabled,className:"hermes-kanban-btn",style:{border:"1px solid currentColor",borderRadius:5,padding:"4px 10px"}},txt);
  const field=(label,element)=>h("label",{style:{display:"grid",gap:3}},label,element);
  const input=(v,set,extra={})=>h("input",{value:v,disabled:busy,onChange:e=>set(e.target.value),...extra});
  const select=(v,set,options)=>h("select",{value:v,disabled:busy,onChange:e=>set(e.target.value)},options.map(o=>h("option",{value:o,key:o},o)));
  const row={display:"flex",gap:12,alignItems:"end",flexWrap:"wrap",margin:"8px 0"};
  const change=(set,v)=>{set(v);setQuote(null);setChosen("");};
  const act=async fn=>{setBusy(true);setNotice("");try{await fn();}catch(e){setNotice(String(e.message||e));}finally{setBusy(false);}};
  function refreshQuote() {return act(async()=>{
    setQuote(null);setChosen("");
    const q=await call("/workbench/preview",{units:Number(units),role,exclusive,deadline:deadline?new Date(deadline).toISOString():null});
    setWaitUntil("");
    setQuote(q);setChosen(q.primary);
  });}
  function launch() {return act(async()=>{
    if(!quote||!title.trim()) return;
    const req={title:title.trim(),body:body.trim(),assignee,budget_quote:quote.quote,budget_route:chosen};
    if(waitUntil)req.budget_wait_until=waitUntil;
    if(waitCard.trim()) req.parents=[waitCard.trim()];
    if(isPlan) Object.assign(req,{template:"plan",plan_reviewer:planReviewer.trim()});
    else if(pr) {
      Object.assign(req,{workspace_kind:"worktree",workspace_path:path,branch_name:branch,fix_key:fix});
      if(targetKind==="Local Git or Forgejo") Object.assign(req,{template:"repository",repository_target:contract,review_group:reviewGroup});
      else Object.assign(req,{template:"PR",completion_contract:contract,review_group:reviewGroup});
    }
    const result=await call("/tasks",req);
    setQuote(null);setTitle("");setBody("");setNotice("Created "+result.task.id+" on "+board+"."); if(onCreated)onCreated();
  });}
  return h("section",{style:{padding:14,display:"grid",gap:9,maxWidth:940}},
    h("h2",null,"Launch budget"),
    h("div",{style:row},field("Assigned profile",select(assignee,v=>{change(setAssignee,v);setRole("team");},["orchestrator","planner","reviewer","qwen-worker-1","qwen-worker-2"])),
      field("Forecast scope",select(role,v=>change(setRole,v),["team",...(["orchestrator","planner","reviewer"].includes(assignee)?[assignee]:[])])),
      field("Comparable work items",input(units,v=>change(setUnits,v),{type:"number",min:1,max:500})),
      field("Optional deadline",input(deadline,v=>change(setDeadline,v),{type:"datetime-local"}))),
    h("label",null,h("input",{type:"checkbox",checked:exclusive,disabled:busy,onChange:e=>change(setExclusive,e.target.checked)}),
      " This subscription will be used exclusively for this job (enables quota calibration)."),
    h("div",{style:row},btn("Preview primary and fallback",refreshQuote,!Number.isInteger(Number(units))||+units<1||+units>500)),
    quote?h("div",null,h("pre",{style:{whiteSpace:"pre-wrap"}},budgetText(quote)),
      field("Use this route for the new card",select(chosen,v=>{setChosen(v);setWaitUntil("");},quote.routes.filter(r=>r.provider===quote.primary ||
        (role!=="team"&&r.available&&(r.unit==="USD"?r.range:r.windows.length && r.windows.every(w=>w.range)))).map(r=>r.provider)))):null,
    quote?h("label",null,"Start ",h("select",{value:waitUntil,onChange:e=>setWaitUntil(e.target.value)},h("option",{value:""},"When ready"),
      ...(quote.routes.find(r=>r.provider===chosen)?.windows||[]).filter(w=>Date.parse(w.reset)>Date.now()).map(w=>h("option",{key:w.label,value:w.reset},"After "+w.label+" reset · "+new Date(w.reset).toLocaleString())))):null,
    field("Card title",input(title,setTitle)),field("Task and acceptance criteria",h("textarea",{value:body,disabled:busy,onChange:e=>setBody(e.target.value)})),
    field("Wait for plan or review card (optional ID)",input(waitCard,setWaitCard)),
    h("label",null,h("input",{type:"checkbox",checked:isPlan,disabled:busy,onChange:e=>{setIsPlan(e.target.checked);change(setAssignee,e.target.checked?"planner":"orchestrator");setRole("team");}})," Create a plan for independent review"),
    isPlan?field("Plan reviewer profile",input(planReviewer,setPlanReviewer)):null,
    !isPlan&&pr?field("Shared PR review group (optional)",input(reviewGroup,setReviewGroup)):null,
    !isPlan?h("label",null,h("input",{type:"checkbox",checked:pr,disabled:busy,onChange:e=>setPr(e.target.checked)})," Use repository worktree template"):null,
    !isPlan&&pr?h("div",{style:row},field("Repository type",select(targetKind,v=>{setTargetKind(v);setContract("");},["Local Git or Forgejo","GitHub"])),field(targetKind==="GitHub"?"GitHub owner/repo or PR URL":"Registered repository name",input(contract,setContract)),field("Checkout root",input(path,setPath)),field("Work branch",input(branch,setBranch)),field("Fix or issue key",input(fix,setFix))):null,
    h("div",{style:row},btn("Launch with "+(chosen||"selected route"),launch,!quote||!title.trim())),
    quote&&role!=="team"?h("div",{style:row},field("Existing card ID",input(card,setCard)),
      btn("Approve selected route for this card",()=>act(async()=>{const r=await call("/workbench/routes/"+encodeURIComponent(card),{quote:quote.quote,provider:chosen});setNotice("Approved "+r.provider+" for "+r.task);setQuote(null);}),!card||!chosen)):null,
    h("details",null,h("summary",null,"Worker queues and timed release"),
      btn("Read queues",()=>act(async()=>setOverview(await call("/workbench/overview")))),
      overview?h("div",{style:row},btn(overview.require_reviews?"All cards require review":"Require review on all cards of this board",()=>act(async()=>{await call("/workbench/policy/require-reviews",{});setOverview(await call("/workbench/overview"));}),overview.require_reviews),
        btn(overview.retry_floor?"Two-attempt minimum enabled":"Raise retry limits below two on this board",()=>act(async()=>{await call("/workbench/policy/retry-floor",{});setOverview(await call("/workbench/overview"));}),overview.retry_floor)):null,
      overview?h("div",null,btn("Set profiles requiring a repository worktree",()=>act(async()=>{const names=window.prompt("Delivery worker profiles, separated by commas. Clear to disable.",(overview.delivery_workers||[]).join(", "));if(names===null)return;await call("/workbench/delivery-workers",{profiles:names.split(",").map(s=>s.trim()).filter(Boolean)});setOverview(await call("/workbench/overview"));})),
        ...Object.entries(overview.workers).flatMap(([name,statuses])=>Object.entries(statuses).map(([status,t])=>h("p",{key:name+status},name+" · oldest "+status+" · "+t.title+" · "+new Date(t.since*1000).toLocaleString()))),
        ...overview.waiting.map(t=>h("p",{key:t.id},t.id+" · "+t.status+" · "+t.reason)),
        ...overview.crashes.map((t,i)=>h("p",{key:i},t.task+" · "+t.count+" crash(es) · exit "+(t.exit_code??"unknown")))):null,
      h("div",{style:row},field("Card ID",input(card,setCard)),field("Release at (your local time)",input(at,setAt,{type:"datetime-local"})),
        btn("Schedule",()=>act(async()=>{const r=await call("/workbench/schedule/"+encodeURIComponent(card),{at:new Date(at).toISOString(),reason:""});setNotice(r.reason);}),!card||!at))),
    h("details",null,h("summary",null,"Model usage and review history"),
      field("Card ID (leave empty for board usage)",input(card,setCard)),
      btn("Read model usage",()=>act(async()=>setActivity(await call("/workbench/usage"+(card?"?task="+encodeURIComponent(card):""))))),
      btn("Compare review submissions",()=>act(async()=>setActivity(await call("/workbench/changes/"+encodeURIComponent(card)))),!card),
      btn("Read plan review",()=>act(async()=>setActivity(await call("/workbench/plans/"+encodeURIComponent(card)))),!card),
      activity&&activity.plan_card?h("div",null,
        h("p",null,"Plan "+activity.plan_card+" · "+activity.status),
        ...activity.history.map((e,i)=>h("details",{key:i,open:i===activity.history.length-1},
          h("summary",null,"Revision "+e.revision+" · "+({workbench_plan_submitted:"Submitted",changes_requested:"Changes requested",workbench_plan_approved:"Approved"}[e.kind])),
          h("pre",{style:{whiteSpace:"pre-wrap"}},e.text)))):activity&&activity.attempts?h("div",null,
        activity.active.length?h("p",null,activity.active.map(r=>r.role+" · "+r.task+" · "+r.state.replaceAll("_"," ")).join(" / ")):null,
        h("table",null,h("thead",null,h("tr",null,...["Card / run","Role","Provider","Calls sent","Prompt tokens","Output tokens","Cache read / write","Reported USD"].map(x=>h("th",{key:x},x)))),
        h("tbody",null,...activity.attempts.map(r=>h("tr",{key:[r.task,r.run,r.provider,r.model].join("/")},
          ...[r.task+" / "+r.run,r.role,r.provider,r.admitted,r.prompt??"—",r.output??"—",(r.cache_read??"—")+" / "+(r.cache_write??"—"),
              r.reported_usd==null?"—":"$"+r.reported_usd.toFixed(4)+" ("+r.priced_calls+" priced)"].map((v,i)=>h("td",{key:i},v)))))),
        h("details",null,h("summary",null,"Time windows, request timing and native session totals"),h("pre",{style:{whiteSpace:"pre-wrap"}},JSON.stringify({hours:activity.rolling_hours,days:activity.days_utc,recent:activity.recent,sessions:activity.native_session_totals},null,2)))):
      activity?h("pre",{style:{whiteSpace:"pre-wrap",maxHeight:"32rem",overflow:"auto"}},JSON.stringify(activity,null,2)):null),
    h("details",null,h("summary",null,"Repository evidence"),
      btn("List configured repositories",()=>act(async()=>{const rr=await call("/workbench/repositories");setRepos(rr);setRepo(rr[0]?.name||"");if(!rr.length)setNotice("No repositories configured.");})),
      h("div",{style:row},field("Registered target or GitHub owner/repo",input(repo,setRepo)),
        field("Pull request number",input(number,setNumber,{type:"number",min:1})),
        btn("Read evidence",()=>act(async()=>{const path=card?"/workbench/evidence/"+encodeURIComponent(card):"/workbench/repositories/"+encodeURIComponent(repo);setProof(await call(path+(number?"?number="+encodeURIComponent(number):"")));}),!repo&&!card)),
      proof?h("pre",{style:{whiteSpace:"pre-wrap"}},JSON.stringify(proof,null,2)):null,
      h("div",null,h("div",{style:row},field("Card ID",input(card,setCard)),field("Reviewer",input(reviewer,setReviewer)),
        btn("Record handoff",()=>act(async()=>{const r=await call("/workbench/handoffs/"+encodeURIComponent(card),{target:repo,number:number?Number(number):null,reviewer});setHead(r.revision.head);setNotice("Review assigned at "+r.revision.head);}),!card||!reviewer||!repo)),
        field("Reviewed commit",input(head,setHead)),field("Verification output",h("textarea",{value:verification,onChange:e=>setVerification(e.target.value)})),
        btn("Record passing review",()=>act(async()=>{await call("/workbench/proof/"+encodeURIComponent(card),{head,reviewer,proof:verification});setNotice("Verification recorded for "+card);}),!card||!head||!reviewer||!verification))),
    notice?h("p",{role:"status"},notice):null);
}

export default {id:"kanban-workbench",name:"Kanban Workbench",defaultEnabled:true,register(ctx){
  function Page(){
    const conn=useValue(host.state.connectionId)||"local", profile=useValue(host.state.profile)||"default";
    const [board,setBoard]=useState("default");
    const call=(path,data)=>ctx.rest(path+(path.includes("?")?"&":"?")+"board="+encodeURIComponent(board),
         data===undefined?{}:{method:"POST",body:data});
    return h("main",{style:{padding:18,overflow:"auto",height:"100%"}},
      h("label",null,"Board ",h("input",{value:board,onChange:e=>setBoard(e.target.value)})),
      h(Workbench,{key:[conn,profile,board].join(":"),call,board}));
  }
  ctx.registerMany([{id:"page",area:ROUTES_AREA,data:{path:"/kanban-workbench"},render:()=>h(Page)},
    {id:"nav",area:SIDEBAR_NAV_AREA,data:{path:"/kanban-workbench",label:"Kanban Workbench",codicon:"tasklist"}}]);
}};
