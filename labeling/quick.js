"use strict";
const $ = id => document.getElementById(id);
const el = (tag, text) => { const n=document.createElement(tag); n.textContent=text??""; return n; };
const fmtDate = value => new Date(value).toLocaleDateString(undefined,{month:"short",day:"numeric",year:"numeric"});
let online=true, data, rows=[], pos=0, draft={}, action=null, saving=false, blocked=false, starting=false;
let seen=new Set(), last=null, prefetch=null, prefetchedAt=0;

async function api(path,body,timeout=20000){
  const token=await financeAccess,headers=token?{Authorization:"Bearer "+token}:{};
  if(body)headers["Content-Type"]="application/json";
  const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),timeout);
  try{
    const r=await fetch(path,{headers,signal:controller.signal,...(body?{method:"POST",body:JSON.stringify(body)}:{})});
    const v=await r.json();
    if(!r.ok){const e=new Error(v.error||"Review request failed.");e.status=r.status;throw e}
    return v;
  }finally{clearTimeout(timer)}
}
function feedback(text,error=false){$("feedback").textContent=text;$("feedback").classList.toggle("error",error)}
function receipt(){const span=$("receipt").querySelector("span");span.textContent=last?`${last.partial?"Partly saved":"Saved"}: ${last.row.merchant}.`:"";$("undo").hidden=!last}
function controls(){
  const locked=saving||blocked;
  for(const c of $("decision").querySelectorAll(".choice,select,.hint button"))c.disabled=locked;
  $("save").disabled=locked||!online||!Object.keys(draft).length;
  $("skip").disabled=saving;$("undo").disabled=saving||starting||(!blocked&&!!row()&&Object.keys(draft).length>0);$("reload").disabled=saving;
}
const row=()=>rows[pos];
async function status(){
  try{
    const s=await api("/api/monitor");online=s.online;
    const stamp=s.lastRun?new Date(s.lastRun).toLocaleString(undefined,{month:"short",day:"numeric",hour:"numeric",minute:"2-digit"}):"not recorded";
    const timing=s.schedule==="Daily update missed"?" · update missed":s.staleRun?" · overdue":s.schedule==="Daily update completed late"?" · late":"";
    $("fresh").textContent=`${online?"Online":"Offline"} · Last update ${stamp}${timing}`;
    const n=s.issues.length;$("attention").textContent=n?` · ${n} ${n===1?"notice":"notices"}`:"";
    const diag=$("diagnostics");diag.replaceChildren(el("p",s.schedule));
    for(const [title,detail,items] of s.issues){const d=el("details");d.append(el("summary",`${title}${items?.length?` (${items.length})`:""}`),el("p",detail));if(items){const ul=el("ul");items.forEach(i=>ul.append(el("li",i)));d.append(ul)}diag.append(d)}
    if(!online)$("intro").textContent="Wealthfolio is offline. Saved update details are available above.";
  }catch(e){online=false;$("fresh").textContent="Status unavailable · refresh to reconnect";$("attention").textContent="";$("diagnostics").replaceChildren(el("p",e.message))}
  $("start").disabled=!online||starting;controls();
}
function batchUrl(only){const q=new URLSearchParams();if(only)q.set("only",only);else if(seen.size)q.set("skip",[...seen].join("\n"));return "/api/quick?"+q}
function resetDraft(){draft={};action=null;blocked=false;$("reload").hidden=true;feedback("");$("save").textContent="Save & next"}
function select(field,value){
  if(saving||blocked)return;
  if(value)draft[field]=value;else delete draft[field];
  action=null;feedback("");$("save").textContent="Save & next";
  if(field==="spender")for(const b of $("people").querySelectorAll("button"))b.setAttribute("aria-pressed",String(b.dataset.value===value));
  else if($("category"))$("category").value=value;
  controls();
}
function hint(container,value,name,field,source){
  container.replaceChildren();if(!value)return;
  container.append(el("span","Suggestion: "));const b=el("button",name);b.type="button";b.className="quiet";b.onclick=()=>select(field,value);container.append(b);
  if(source)container.append(el("span",` · ${source}`))
}
function account(a){return [a?.name,a?.type&&!a?.name?.toLowerCase().includes(a.type.toLowerCase())?a.type:"",a?.ending?`•••• ${a.ending}`:""].filter(Boolean).join(" · ")}
function render(focus=false){
  resetDraft();const r=row();$("welcome").hidden=!!r;$("batch").hidden=!r;receipt();
  if(!r){$("welcome").querySelector("h2").textContent=rows.length?"Batch complete":"Nothing to review";
    $("intro").textContent=rows.length?"Your saved choices are recorded. Skipped purchases were left unchanged.":"No more eligible purchases in this visit.";
    $("start").textContent="Review next purchases";$("start").disabled=!online;if(focus)$("start").focus({preventScroll:true});return}
  $("position").textContent=`${pos+1} of ${rows.length}`;
  $("ticks").replaceChildren(...rows.map((_,i)=>{const tick=el("i");tick.className=i<=pos?"past":"";return tick}));
  $("merchant").textContent=r.merchant;
  $("amount").textContent=new Intl.NumberFormat(undefined,{style:"currency",currency:r.currency}).format(r.amount);
  $("meta").textContent=`${fmtDate(r.date+"T12:00:00")} · ${r.kind}`;
  $("source").textContent=[r.account.institution||"Bank not reported",account(r.account)||"Account not reported"].join(" · ");
  const detail=$("evidence"),dl=detail.querySelector("dl");dl.replaceChildren();detail.open=false;
  const facts=[...r.details];if(r.counterpart)facts.unshift([r.counterpartLabel,[r.counterpart.institution,account(r.counterpart)].filter(Boolean).join(" · ")]);
  else if(r.unlinkedPayment)facts.unshift(["Destination","No linked account"]);
  if(r.cardmember)facts.push(["Cardmember",`${r.cardmember} (payer, not beneficiary)`]);facts.forEach(([k,v])=>dl.append(el("dt",k),el("dd",v)));
  detail.hidden=!facts.length;
  const who=$("people");who.replaceChildren();
  if(r.chooseSpender){for(const v of data.spenders){const b=el("button",v);b.type="button";b.className="choice";b.dataset.value=v;b.setAttribute("aria-pressed","false");b.onclick=()=>select("spender",draft.spender===v?"":v);who.append(b)}}
  else who.append(el("strong",r.spender||"Left unassigned"));
  hint($("whohint"),r.chooseSpender&&r.suggestedSpender,r.suggestedSpender,"spender");
  if(!r.chooseSpender)$("whohint").textContent=r.spenderBy||"Existing decision";
  const box=$("categorycontrol");box.replaceChildren();
  if(r.chooseCategory){const s=el("select");s.id="category";s.add(new Option("Choose a category…",""));
    for(const [k,v] of Object.entries(data.categories).sort((a,b)=>a[1].localeCompare(b[1])))s.add(new Option(v,k));s.onchange=()=>select("category",s.value);box.append(s)}
  else box.append(el("strong",r.categories.map(c=>data.categories[c]||"Assigned").join(", ")));
  hint($("cathint"),r.chooseCategory&&r.suggestedCategory,data.categories[r.suggestedCategory],"category",r.categoryHintSource);
  controls();if(focus)$("merchant").focus({preventScroll:true});
}
async function start(){
  if(starting||saving)return;starting=true;controls();$("start").disabled=true;$("loading").textContent="Loading purchases…";
  try{
    data=await (prefetch&&performance.now()-prefetchedAt<10000?prefetch:api(batchUrl()));
    rows=data.rows;pos=0;render(true);$("loading").textContent="";if(data.hintNotice)feedback(data.hintNotice);
  }catch(e){$("loading").textContent=e.name==="AbortError"?"Loading timed out. Try again.":"Could not load purchases. "+e.message;$("start").textContent="Retry loading"}
  finally{starting=false;prefetch=null;$("start").disabled=!online;controls()}
}
async function reloadCurrent(){
  const r=row();if(!r||saving)return;saving=true;controls();feedback("Checking this purchase…");
  try{const fresh=await api(batchUrl(r.id));if(fresh.rows.length){rows[pos]=fresh.rows[0];data.categories=fresh.categories}else{seen.add(r.id);pos++}render(true)}
  catch(e){feedback("Could not reload. "+e.message,true);$("reload").hidden=false}
  finally{saving=false;controls()}
}
async function save(e){
  e.preventDefault();if(saving||blocked||!Object.keys(draft).length)return;
  const r=row();saving=true;controls();action??=crypto.randomUUID();feedback(`Saving ${r.merchant}…`);$("save").textContent="Saving…";
  try{
    const out=await api("/api/quick",{id:r.id,state:r.state,choices:draft,action},45000);
    last={action:out.action,row:r,partial:!!out.partial};
    if(out.partial){blocked=true;$("reload").hidden=false;$("save").textContent="Save & next";feedback(`Confirmed: ${out.saved.join(", ")}. Reload to check the remaining choice, or undo.`,true);receipt()}
    else{seen.add(r.id);pos++;render(true)}
  }catch(err){
    const conflict=err.status===409;blocked=conflict;$("reload").hidden=false;
    feedback(conflict?err.message:err.status===423?"Another update is in progress. Your choices are still here; retry shortly.":"Could not confirm the save. Retry the same choices or reload to check this purchase.",true);
    $("save").textContent="Retry save";
  }finally{saving=false;controls()}
}
$("decision").onsubmit=save;
$("skip").onclick=()=>{if(saving||!row())return;seen.add(row().id);pos++;render(true)};
$("undo").onclick=async()=>{
  if(!last||saving)return;const target=last;saving=true;controls();
  try{await api("/api/quick/undo",{action:target.action});last=null;seen.delete(target.row.id);receipt();
    const fresh=await api(batchUrl(target.row.id));if(fresh.rows.length){const j=rows.findIndex(r=>r.id===target.row.id);if(j>=0){rows[j]=fresh.rows[0];pos=j}else{rows=[fresh.rows[0]];pos=0}render(true);feedback("Previous choice undone.")}}
  catch(e){$("receipt").querySelector("span").textContent=`${target.row.merchant}: ${e.message}. Reload to check the current decision.`}
  finally{saving=false;controls()}
};
$("reload").onclick=reloadCurrent;$("start").onclick=start;$("refresh").onclick=status;
status().then(()=>{if(online&&!starting&&!data){prefetchedAt=performance.now();prefetch=api(batchUrl());prefetch.catch(()=>{})}});
setInterval(()=>{if(!document.hidden&&!saving)status()},60000);
