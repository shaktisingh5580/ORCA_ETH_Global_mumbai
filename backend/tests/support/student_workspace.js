/* Purpose: display mission events, provider identities, signed artifacts and sandbox accounts.
   Behavior: replay only recorded facts available at the cursor, poll durable runs and inspect receipts.
   References: main_implementation plan.md P08/P09/P13 and frontend.md. Phase: P08/P09/P13. */
"use strict";

function eventKind(event) {
  if (event.category === "finance" || event.financial_state) return "finance";
  if (event.category === "tool" || event.artifact || event.review_of || event.verdict ||
      /signed (analysis|review)|evidence|reproduc|challenge|matched/i.test(event.action)) return "evidence";
  if (event.recipient || event.message_id || event.method || event.category === "exchange") return "exchange";
  return "mission";
}

function campusParticipants(events) {
  const people = new Map();
  function record(name, props = {}) {
    if (typeof name !== "string" || !name.trim()) return;
    people.set(name, {...(people.get(name) || {}), ...props, name});
  }
  for (const event of events) {
    record(event.actor);
    record(event.recipient);
    for (const participant of event.participants || []) record(participant.name, participant);
  }
  return Array.from(people.values());
}

function financeAt(events, cursor, currentState) {
  for (let i = Math.min(cursor, events.length - 1); i >= 0; i--) {
    if (events[i].finance) return events[i].finance;
  }
  return cursor === events.length - 1 ? currentState?.finance || null : null;
}

function money(minor) {
  return Number.isSafeInteger(minor) ? (minor / 100).toLocaleString("en-US",
    {style:"currency", currency:"USD"}) : "—";
}

function evidenceLines(message, taskId) {
  // The hosted catalog URL identifies a version. Rendering requires no network lookup.
  const surface=message?.createSurface;
  const exact=(obj,keys)=>obj && typeof obj==="object" && !Array.isArray(obj) &&
    Object.keys(obj).length===keys.length && keys.every(k=>Object.hasOwn(obj,k));
  if(!exact(message,["version","createSurface"]) || message.version!=="1.0" ||
      !exact(surface,["surfaceId","catalogId","components"]) ||
      surface.surfaceId!=="evidence_"+String(taskId).replaceAll("-","") ||
      surface.catalogId!=="https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json" ||
      !Array.isArray(surface.components) || surface.components.length<2 || surface.components.length>5)return [];
  const [root,...nodes]=surface.components;
  if(!exact(root,["id","component","children"]) || root.id!=="root" || root.component!=="Column" ||
      !Array.isArray(root.children) || root.children.length!==nodes.length ||
      new Set(root.children).size!==nodes.length)return [];
  const textById=new Map();
  for(const node of nodes) {
    if(!exact(node,["id","component","text"]) || !/^line_[0-3]$/.test(node.id) ||
        node.component!=="Text" || typeof node.text!=="string" || node.text.length>512)return [];
    textById.set(node.id,node.text);
  }
  return root.children.every(id=>textById.has(id)) ? root.children.map(id=>textById.get(id)) : [];
}

function stationPositions(count) {
  if(count<=4)return [[.50,.25],[.22,.51],[.78,.51],[.50,.80]];
  const rows=Math.ceil(count/3);
  return Array.from({length:count},(_,i)=>[(i%3+.5)/3,(Math.floor(i/3)+.7)/rows]);
}

function drawCampus(canvas, stations, sequence, pulse) {
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const bounds = canvas.getBoundingClientRect();
  const w = bounds.width, h = bounds.height;
  if (w < 1 || h < 1) return;
  const scale = Math.min(window.devicePixelRatio || 1, 2);
  const pw = Math.round(w * scale), ph = Math.round(h * scale);
  if (canvas.width !== pw || canvas.height !== ph) {
    canvas.width = pw;
    canvas.height = ph;
  }
  ctx.setTransform(scale, 0, 0, scale, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const t = Math.min(w / 570, h / 335, 1.24);
  const positions = stationPositions(stations.length).map(([x,y]) => [x*w, y*h-17*t]);
  const colors = ["#95e2c2","#8bc6e1","#e7b781","#c6b1e0"];
  function stroke(points, color, size=1) {
    ctx.beginPath(); ctx.moveTo(...points[0]);
    for (const p of points.slice(1)) ctx.lineTo(...p);
    ctx.strokeStyle=color; ctx.lineWidth=size; ctx.stroke();
  }
  // A fixed topographic floor provides depth and keeps idle facilities visually still.
  for (let i = -h*2; i < w+h*2; i+=46*t) {
    stroke([[i,0],[i+h*1.9,h]], "#6ea6a415");
    stroke([[i,0],[i-h*1.9,h]], "#6ea6a415");
  }
  const byName = new Map(stations.map((s, i) => [s?.name, i]));
  const paths = new Map();
  const latest = sequence.at(-1);
  const animatedReceipts = new Set();
  function eventEdges(ev) {
    if (ev.financial_state === "confirmed" && ev.finance?.receipts?.length) {
      const edges = [];
      for (const receipt of ev.finance.receipts) {
        if (receipt.status === "confirmed" && !animatedReceipts.has(receipt.receipt_id)) {
          animatedReceipts.add(receipt.receipt_id);
          edges.push(["Coordinator",receipt.provider_name]);
        }
      }
      return edges;
    }
    if (ev.actor && ev.recipient) return [[ev.actor, ev.recipient]];
    if (ev.remote_task && ev.artifact && /^Signed (review|analysis)/i.test(ev.action)) {
      return [[ev.actor,"Coordinator"]];
    }
    return [];
  }
  for (const ev of sequence) {
    for (const [from,to] of eventEdges(ev)) {
      const a=byName.get(from), b=byName.get(to);
      if (a == null || b == null || a===b) continue;
      paths.set(a+"-"+b,{a,b,ev});
    }
  }
  for (const {a,b,ev} of paths.values()) {
    const [sx,sy] = positions[a], [ex,ey] = positions[b];
    const midX = (sx+ex)/2, midY = (sy+ey)/2 - 13*t;
    const active = ev === latest;
    const color = eventKind(ev)==="finance" ? "#e8bd84" : "#9edfc6";
    ctx.beginPath(); ctx.moveTo(sx, sy); ctx.quadraticCurveTo(midX,midY,ex,ey);
    ctx.strokeStyle = active ? color : "#68949190"; ctx.lineWidth = active ? 2*t : t; ctx.stroke();
    if (active && pulse !== null) {
      const f = pulse, u=1-f;
      ctx.beginPath();
      ctx.arc(u*u*sx+2*u*f*midX+f*f*ex,u*u*sy+2*u*f*midY+f*f*ey,3.2*t,0,2*Math.PI);
      ctx.fillStyle = color; ctx.fill();
    }
  }
  function polygon(points, color, outline) {
    ctx.beginPath(); ctx.moveTo(...points[0]); for(const p of points.slice(1)) ctx.lineTo(...p);
    ctx.closePath(); ctx.fillStyle=color; ctx.fill(); ctx.strokeStyle=outline; ctx.lineWidth=.9; ctx.stroke();
  }
  for(let i=0;i<positions.length;i++) {
    const [cx,cy]=positions[i], entity=stations[i];
    const active=!!entity && !!latest && [latest.actor, latest.recipient].includes(entity.name);
    const c=entity?colors[i%colors.length]:"#72868a";
    ctx.save(); ctx.translate(cx,cy); ctx.scale(t,t);
    if (active) {
      ctx.beginPath(); ctx.ellipse(0,2,47,17,0,0,2*Math.PI);
      ctx.strokeStyle=c; ctx.lineWidth=1.25; ctx.stroke();
    }
    function block(x,y,rx,ry,height,top,side,front) {
      const a=[x-rx,y], b=[x,y-ry], d=[x+rx,y], e=[x,y+ry];
      polygon([a,b,d,e],top,"#6a969660");
      polygon([a,e,[x,y+ry+height],[x-rx,y+height]],side,"#6a96964a");
      polygon([e,d,[x+rx,y+height],[x,y+ry+height]],front,"#6a96964a");
    }
    block(0,-6,39,13,5,"#2a4448","#162c32","#20393e");
    block(0,-14,27,10,8,"#38585b","#1f363e","#2b4449");
    if(i===0) {
      block(-2,-26,17,7,12,"#5f8782","#294c4a","#355d57");
      stroke([[-12,-26],[-2,-22],[10,-26]],c,2);
      stroke([[-2,-34],[-2,-43]],c,1.3);
      ctx.beginPath();ctx.arc(-2,-44,2.5,0,Math.PI*2);ctx.fillStyle=c;ctx.fill();
    } else if (i===1) {
      for(const x of [-9,8]) {
        block(x,-26+(x>0?4:0),9,4,13,"#496a78","#283e4b","#354f59");
        stroke([[x-6,-21+(x>0?4:0)],[x,-19+(x>0?4:0)]],c,2);
      }
    } else if(i===2) {
      block(0,-23,19,7,9,"#786b58","#4b4138","#554c3f");
      for(let j=-9;j<=9;j+=6) stroke([[j,-26+Math.abs(j)*.3],[j+4,-28+Math.abs(j+4)*.3]],c,1.2);
    } else {
      block(0,-20,16,6,6,"#665e76","#3a384c","#49465b");
      ctx.beginPath();ctx.arc(0,-24,9,Math.PI,0);ctx.lineTo(9,-21);ctx.lineTo(-9,-21);ctx.closePath();
      ctx.fillStyle="#7c7592";ctx.fill();ctx.strokeStyle=c;ctx.stroke();
      stroke([[0,-32],[0,-22],[7,-23]],c,1);
    }
    ctx.restore();
  }
}

function initMissionControl() {
  const el = id => document.getElementById(id);
  function tag(name, text, cls) {
    const item = document.createElement(name);
    if (text !== undefined) item.textContent = String(text);
    if (cls) item.className = cls;
    return item;
  }
  function dt(list, key, value) {
    if (value === null || value === undefined || value === "") return;
    list.append(tag("dt", key), tag("dd", value));
  }
  function raw(label, value, cls) {
    const d=tag("details", undefined, cls);
    d.append(tag("summary",label),tag("pre",JSON.stringify(value,null,2)));
    return d;
  }
  function detailsList(object) {
    const list=tag("dl");
    for (const [key,value] of Object.entries(object)) dt(list, key.replaceAll("_"," "), value);
    return list;
  }
  const idleRoles = ["Coordinator","Analysis station","Alternate station","Review station"];
  const slotFor = (person, index) => {
    if(person.name === "Coordinator" || /coordinator/i.test(person.role || "")) return 0;
    if(/review/i.test((person.capability || "")+" "+(person.role || ""))) return 3;
    return index === 0 ? 1 : 2;
  };
  let state={status:"idle",events:[]}, archiveId="", focus=null, picked=null, tab="activity";
  let playback=null, polling=false, starting=false, stations=[], preview=[], activeSeq="", frame=null;
  let archiveVersion="", renderSignature="", economy=null, historyBusy=false;
  const reducedMotion=window.matchMedia("(prefers-reduced-motion: reduce)");
  const events=()=>state.events || [];
  const index=()=>focus===null ? events().length-1 : events().findIndex(e=>e.sequence===focus);
  const selected=()=>events()[index()];
  const atEnd=()=>index()===events().length-1;
  function roleOf(p) {
    return p.role || p.capability || (p.name==="Coordinator"?"Mission coordinator":"Mission participant");
  }
  function updateDiagram(animate) {
    if(frame !== null) cancelAnimationFrame(frame);
    frame=null;
    const start=performance.now();
    const draw=now=>{
      const elapsed=(now-start)/940;
      const pulse=animate && !reducedMotion.matches && elapsed<1 ? elapsed : null;
      drawCampus(el("network"),stations,preview,pulse);
      if(pulse!==null) frame=requestAnimationFrame(draw);
      else frame=null;
    };
    draw(start);
  }
  function focusParticipant(person) {
    picked=person.name; tab="activity"; updateViews(false);
  }
  function facilityButton(person, slot, selectedName) {
    const button=tag("button",undefined,"facility");button.type="button";
    button.dataset.station=String(slot);
    button.setAttribute("aria-pressed",String(person.name===selectedName));
    const mark=tag("span",person.name.split(/\s+/).map(n=>n[0]).slice(0,2).join(""),"facility-mark");
    mark.setAttribute("aria-hidden","true");
    const title=tag("span");title.append(tag("b",person.name),tag("small",roleOf(person)));
    button.append(mark,title);button.onclick=()=>focusParticipant(person);return button;
  }
  function directory() {
    const people=campusParticipants(preview);
    const slots=Array(4).fill(null);
    let analysts=0;
    for(const person of people) {
      let slot = slotFor(person,analysts);
      if(slot===1 || slot===2) analysts++;
      if(!slots[slot] || person.name===picked) slots[slot]=person;
    }
    stations=people.length>4 ? people : slots;
    const query=el("search").value.toLowerCase().trim(), list=el("facilities");
    list.replaceChildren();
    for(const p of people.filter(p=>(p.name+" "+roleOf(p)+" "+(p.capability || "")).toLowerCase().includes(query))) {
      list.append(facilityButton(p, stations.indexOf(p), picked));
    }
    if(!list.children.length) list.append(tag("p",people.length?"No matching facilities.":"Providers appear as the mission records them.","empty"));
    el("facility-count").textContent=people.length?String(people.length):"";
    const rooms=el("rooms");rooms.replaceChildren();
    const coords=stationPositions(stations.length);
    for(let s=0;s<stations.length;s++) {
      const person=stations[s];
      const b=tag("button",person?.name || idleRoles[s],"station");b.type="button";b.dataset.station=String(s);b.disabled=!person;
      b.style.left=(coords[s][0]*100)+"%";b.style.top=(coords[s][1]*100)+"%";
      b.setAttribute("aria-label",person?"Inspect "+person.name:idleRoles[s]+" · awaiting participation");
      b.setAttribute("aria-pressed",String(Boolean(person && person.name===picked)));
      if(person)b.onclick=()=>focusParticipant(person);rooms.append(b);
    }
  }
  function eventDetails(container, ev) {
    if(!ev) {
      container.append(tag("h3","Awaiting a mission"),tag("p","Start a mission or open a saved run to inspect provider messages, task assignments, and evidence."));
      return;
    }
    container.append(tag("p",eventKind(ev),"eyebrow"),tag("h3",ev.action));
    const list=tag("dl");dt(list,"Sender",ev.actor);dt(list,"Recipient",ev.recipient);dt(list,"Recorded",time(ev.time));
    const omit=new Set(["sequence","actor","action","recipient","time","category","finance","participants"]);
    for(const [key,value] of Object.entries(ev)) {
      if(!omit.has(key) && typeof value!=="object")dt(list,key.replaceAll("_"," "),value);
    }
    container.append(list);
    for(const [key,value] of Object.entries(ev)) {
      if(value && typeof value==="object" && key!=="finance")container.append(raw(key==="presentation"?"A2UI message":key.replaceAll("_"," "),value));
    }
    if(ev.finance)container.append(raw("Ledger at this event",ev.finance));
  }
  function facilityDetails(container) {
    const p=campusParticipants(preview).find(person=>person.name===picked);
    if(!p) return false;
    container.append(tag("p","Facility","eyebrow"),tag("h3",p.name),tag("p",roleOf(p)));
    const list=tag("dl");
    for(const [key,value] of Object.entries(p)){
      if(key==="name"||key==="role")continue;
      if(key==="fee_minor"){dt(list,"Published sandbox fee",money(value));continue;}
      if(value!==null && typeof value!=="object")dt(list,key.replaceAll("_"," "),value);
    }
    const records=preview.filter(ev=>[ev.actor, ev.recipient].includes(p.name));
    dt(list,"Recorded activity",records.at(-1)?.action || "Discovered");container.append(list);
    if(records.length){
      const button=tag("button","Inspect last event");button.type="button";
      button.onclick=()=>choose(records.at(-1).sequence);container.append(button);
    }
    return true;
  }
  function time(value) {
    if(!value)return undefined;
    const d=new Date(value);return Number.isNaN(d.getTime())?String(value):d.toLocaleTimeString([], {hour:"2-digit",minute:"2-digit",second:"2-digit"});
  }
  function amountLine(container,label,value) {
    const line=tag("div",undefined,"money-row");line.append(tag("span",label),tag("span",money(value),"money"));container.append(line);
  }
  function showFinance(container) {
    const f=financeAt(events(), index(), state);
    container.append(tag("p","Local settlement ledger","eyebrow"),tag("h3","Sandbox USD"));
    if(!f)container.append(tag("p","No ledger entry at this point in the mission."));
    else {
      amountLine(container,"Authorized budget",f.budget_minor);amountLine(container,"Reserved",f.reserved_minor);
      amountLine(container,"Provider earnings",f.provider_net_minor);amountLine(container,"Commission",f.commission_minor);
      amountLine(container,"Refunded",f.refund_minor);
      if(f.state)container.append(tag("p","Ledger state · "+f.state));
      for(const receipt of f.receipts || []) {
        const element=tag("details",undefined,"receipt");element.append(tag("summary",(receipt.provider_name || receipt.role || "Provider")+" · "+money(receipt.net_minor)));
        element.append(detailsList({status:receipt.status, receipt:receipt.receipt_id, provider:receipt.provider_id,role:receipt.role,
          "Agreed fee":money(receipt.gross_minor),"Fee":money(receipt.commission_minor),"Evidence digest":receipt.artifact_digest,"Review digest":receipt.review_digest}));
        if(state.run_id && receipt.task_id) {
          const ref=tag("a","Inspect Arkiv disclosure");ref.target="_blank";ref.rel="noopener";
          ref.href="/runs/"+encodeURIComponent(state.run_id)+"/contributions/"+encodeURIComponent(receipt.task_id);
          element.append(ref);
          if(receipt.ledger_attestation) {
            const download=tag("a","Download signed sandbox receipt");
            download.download="orca-"+receipt.role+"-receipt.json";
            download.href="/runs/"+encodeURIComponent(state.run_id)+"/receipts/"+encodeURIComponent(receipt.task_id);
            element.append(download);
          }
        }
        container.append(element);
      }
    }
    if(f?.state==="challenged" && state.status==="challenged" && atEnd() && focus===null && state.run_id){
      const reject=tag("button","Reject challenged result & refund hold");reject.type="button";
      reject.onclick=()=>rejectMission(reject);container.append(reject);
    }
    if(economy && focus===null) {
      container.append(tag("h3","Network accounts"));
      amountLine(container,"Settled volume",economy.settlement_volume_minor);
      amountLine(container,"Fees earned",economy.commission_minor);
      for(const org of economy.institutions)amountLine(container,org.provider_name,org.earned_minor);
    }
  }
  function showArtifacts(container) {
    container.append(tag("p","Research record","eyebrow"),tag("h3","Evidence & review"));
    const artifacts=preview.filter(e=>eventKind(e)==="evidence"||e.source);
    for (const ev of artifacts.filter(e=>e.presentation)) {
      const lines=evidenceLines(ev.presentation,ev.task_id);
      if(!lines.length)continue;
      const section=tag("section",undefined,"agent-evidence");
      section.dataset.surface=ev.presentation.createSurface.surfaceId;
      section.append(tag("small",ev.actor),tag("h3",lines[0]));
      for(const line of lines.slice(1))section.append(tag("p",line));
      container.append(section);
    }
    const study=preview.find(ev=>ev.source?.kind==="noaa_mur")?.source;
    if(study) {
      container.append(tag("h3",study.label),detailsList({
        "January 2025":study.current_mean_celsius.toFixed(3)+" °C",
        "Mean of 20 Januaries":study.baseline_mean_celsius.toFixed(3)+" °C",
        "Difference":study.difference_celsius.toFixed(3)+" °C",
        "Scope":study.review_scope,
      }));
    }
    if(!artifacts.length)container.append(tag("p","Evidence appears when a provider returns a result or a source record."));
    for(const ev of artifacts) {
      const d=tag("details",undefined,"evidence-card");d.append(tag("summary",ev.action));
      const inner=tag("div");eventDetails(inner,ev);d.append(inner);container.append(d);
    }
    if(state.report && atEnd()) {
      container.append(raw("Signed analyst artifact",state.report.analyst_artifact),raw("Signed reviewer artifact",state.report.reviewer_artifact));
      const link=tag("a","Download signed mission record");link.href=state.run_id ? "/runs/"+encodeURIComponent(state.run_id)+"/report.json" : "/report.json";
      link.download="orca-mission.json";container.append(link);
    }
  }
  function inspector() {
    for(const name of ["activity","finance","artifacts"])el(name+"-tab").setAttribute("aria-pressed",String(tab===name));
    const content=el("detail");content.replaceChildren();
    if(tab==="finance")showFinance(content);
    else if(tab==="artifacts")showArtifacts(content);
    else if(!picked || !facilityDetails(content))eventDetails(content, selected());
  }
  function timeline() {
    const container=el("events");container.replaceChildren();
    const filter=el("filter").value;
    for(const ev of events().filter(ev=>!filter || eventKind(ev)===filter)) {
      const item=tag("li"), button=tag("button",undefined,"event"); button.type="button";
      button.value=String(ev.sequence);button.setAttribute("aria-current",ev.sequence===selected()?.sequence?"step":"false");
      const meta=tag("small");meta.append(tag("span",String(ev.sequence).padStart(2,"0"),"seq"),tag("span",ev.actor));
      button.append(tag("b",ev.action),meta);button.onclick=()=>choose(ev.sequence);item.append(button);container.append(item);
    }
    if(!container.children.length)container.append(tag("li",events().length?"No matching events.":"Mission events will appear here.","empty"));
    const active=container.querySelector('[aria-current="step"]');
    if(active) {
      const listBox=container.getBoundingClientRect(), box=active.getBoundingClientRect();
      if(box.right>listBox.right || box.left<listBox.left) container.scrollLeft+=box.left-listBox.left-15;
    }
    const range=el("cursor");range.max=String(Math.max(1,events().length));range.value=String(Math.max(1,index()+1));range.disabled=events().length<2;
    range.setAttribute("aria-valuetext", selected() ? selected().sequence+" · "+selected().action : "No events");
  }
  function updateViews(animate=true) {
    preview=events().slice(0,index()+1);
    const current=selected(), seqKey=(state.run_id||"")+":"+current?.sequence;
    directory();inspector();timeline();updateDiagram(animate && seqKey!==activeSeq);activeSeq=seqKey;
    el("viewmode").textContent=focus!==null?"Replay":state.status==="running"?"Live mission":events().length?"Run record":"Standby";
    const status=el("status");
    status.textContent=focus!==null?(current?.action||"Recorded event"):state.error || (state.status==="running" ? current?.action || "Starting providers…" :
      state.report?.verdict?.verdict ? "Review "+state.report.verdict.verdict : state.status==="idle"?"Ready for a mission":state.status || "Ready");
    status.dataset.tone=state.error || state.status==="challenged"?"warn":events().length?"good":"";
    el("position").textContent=events().length ? (index()+1)+" / "+events().length : "";
    el("replay").disabled=events().length<2;
  }
  function pause(){if(playback!==null)clearInterval(playback);playback=null;el("replay").textContent="Play replay";}
  function choose(sequence,stop=true){if(stop)pause();picked=null;focus=sequence;updateViews();}
  function reset(){pause();focus=null;picked=null;activeSeq="";renderSignature="";}
  function render(next) {
    if ((state.run_id||"") !== (next.run_id||""))reset();
    state=next;
    const sig=JSON.stringify([state.run_id, state.events?.length, state.status, state.error, Boolean(state.report),state.finance?.state]);
    if(sig!==renderSignature){renderSignature=sig;updateViews();}
    el("start").disabled=starting || state.status==="running" || (!archiveId && state.status==="loading");
  }
  async function json(url, options={}) {
    const response=await fetch(url,{cache:"no-store",...options});
    if(!response.ok){
      const error=await response.json().catch(()=>({}));
      throw Error(typeof error.detail==="string"?error.detail:"Request failed ("+response.status+").");
    }
    return response.json();
  }
  function notice(msg=""){el("notice").textContent=msg;el("notice").hidden=!msg;}
  if(location.protocol==="file:" || location.pathname.endsWith("/student_workspace.html")) {
    updateViews(false);
    el("connection").textContent="Static preview";
    el("status").textContent="Open Mission Control to connect to the local service.";
    const live=tag("a","Open live Mission Control");
    live.href="http://127.0.0.1:8766/";
    el("notice").replaceChildren(live);
    el("notice").hidden=false;
    document.querySelectorAll("button,input,select").forEach(control=>{control.disabled=true;});
    return;
  }
  async function loadRoster() {
    const {providers}=await json("/providers");
    el("provider-roster").replaceChildren(...providers.map(p=>
      tag("li",p.name+" · "+p.role+" · "+money(p.fee_minor))
    ));
  }
  const onboarding=el("provider-form");
  onboarding.closest("details").addEventListener("toggle",event=>{
    if(event.currentTarget.open)loadRoster().catch(err=>{el("provider-result").textContent=err.message;});
  });
  onboarding.addEventListener("submit",async event=>{
    event.preventDefault();
    const button=onboarding.querySelector("button");
    button.disabled=true;
    try {
      const provider=await json("/providers",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({name:el("provider-name").value.trim(),role:el("provider-role").value,fee_minor:Number(el("provider-fee").value)})});
      el("provider-result").textContent=provider.name+" can quote on the next mission.";
      await loadRoster();
    } catch(err) {el("provider-result").textContent=err.message;}
    finally {button.disabled=false;}
  });
  async function refresh() {
    if(polling)return;
    polling=true;const wanted=archiveId;
    try{
      const next=await json(wanted?"/runs/"+encodeURIComponent(wanted):"/state");
      if(wanted!==archiveId)return;
      render(next);el("connection").textContent="Workspace connected";el("connection").dataset.tone="good";
    }catch(err){
      if(wanted===archiveId){el("connection").textContent="Reconnecting";el("connection").dataset.tone="warn";el("status").textContent=err.message;}
    }finally{polling=false;}
  }
  async function updateArchive() {
    if(historyBusy)return;historyBusy=true;
    try{
      const record=await json("/runs");
      const entries=record.runs || [], version=JSON.stringify(entries.map(r=>[r.run_id,r.status]));
      if(version!==archiveVersion){
        archiveVersion=version;const select=el("archive");select.replaceChildren(new Option("Current mission",""));
        for(const run of entries) select.append(new Option((run.scenario || "Run")+" · "+run.status+" · "+run.run_id.slice(0,8),run.run_id));
        select.value=archiveId;
        economy=null;
        try{economy=await json("/economy");if(tab==="finance")inspector();}catch{/* The mission ledger remains available. */}
      }
    }catch{/* Keep the selected mission on transient history failures. */}finally{historyBusy=false;}
  }
  async function rejectMission(button) {
    const id=state.run_id;
    if(!confirm("Reject the challenged analysis and refund its held sandbox allocation?"))return;
    button.disabled=true;
    try{await json("/runs/"+encodeURIComponent(id)+"/reject",{method:"POST"});await refresh();await updateArchive();}
    catch(err){notice(err.message);button.disabled=false;}
  }
  el("archive").onchange=()=>{archiveId=el("archive").value;reset();notice();refresh();};
  el("search").oninput=directory;
  el("filter").onchange=timeline;
  el("cursor").oninput=()=>{const ev=events()[Number(el("cursor").value)-1];if(ev)choose(ev.sequence);};
  for(const name of ["activity","finance","artifacts"])el(name+"-tab").onclick=()=>{tab=name;picked=null;inspector();};
  el("latest").onclick=()=>{pause();picked=null;focus=null;updateViews();};
  el("replay").onclick=()=>{
    if(playback!==null){pause();return;}
    let i=0;choose(events()[0].sequence,false);el("replay").textContent="Pause replay";
    const count=events().length;
    playback=setInterval(()=>{if(++i>=count){pause();return;}choose(events()[i].sequence,false);},1350);
  };
  function setupSource() {
    const mur=el("source").value==="noaa_mur";
    el("readings").disabled=mur;el("challenge").disabled=mur;
    if(mur)el("challenge").checked=false;
    el("correction-label").hidden=!el("challenge").checked;
    if(!el("challenge").checked)el("correct").checked=false;
    el("source-note").hidden=!mur;
  }
  el("source").onchange=setupSource;el("challenge").onchange=setupSource;
  el("mission-form").onsubmit=async event=>{
    event.preventDefault();notice();starting=true;el("start").disabled=true;
    try{
      const source=el("source").value, fields=el("readings").value.split(",").map(s=>s.trim()), readings=fields.map(Number);
      if(source==="synthetic" && (fields.includes("") || readings.length<2 || readings.length>100 || readings.some(n=>!Number.isFinite(n) || n< -5 || n>50)))throw Error("Enter 2–100 comma-separated readings between −5 and 50 °C.");
      const budget=el("budget").value.trim();
      if(!/^\d{1,7}(\.\d{1,2})?$/.test(budget))throw Error("Use a positive sandbox budget with up to two decimal places.");
      const cents=Math.round(Number(budget)*100);
      if(cents<=0)throw Error("Enter a positive sandbox budget.");
      const body={source,scenario:el("scenario").value,challenge:el("challenge").checked,resolve_challenge:el("correct").checked,budget_cents:cents};
      if(source==="synthetic")body.readings=readings;
      await json("/runs",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
      archiveId="";el("archive").value="";reset();tab="activity";await refresh();await updateArchive();
    }catch(err){notice(err.message);}
    finally{starting=false;el("start").disabled=state.status==="running";}
  };
  new ResizeObserver(()=>updateDiagram(false)).observe(el("map"));
  setupSource();updateViews(false);refresh();updateArchive();
  setInterval(refresh,900);setInterval(updateArchive,4000);
}

if (typeof document!=="undefined")initMissionControl();
if (typeof module!=="undefined" && module.exports)module.exports={eventKind,campusParticipants,financeAt,money,evidenceLines};
