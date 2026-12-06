/* Purpose: show authorized main-plan runs, stations and provider events in the browser.
   Behavior: refresh scoped reads, restore selections and discard responses from a previous scope.
   Refs: main_implementation plan.md P05/P08/P09 and api design.md §17.1. Phase: P08/P09. */
const el = id => document.getElementById(id);
const levels = ['organization', 'project', 'investigation', 'run'];
const selection = Object.fromEntries(levels.map(id => [id, '']));
const sessionKey = 'orca.research.session.v1';
let config, session, refresh, timer, selectedAgent = '', version = 0;
let dispatchEvents = [], replaySequence = null;

function clearRun() {
  dispatchEvents = [];
  for (const id of ['stages', 'agents', 'activity', 'detail']) el(id).replaceChildren();
  el('inspector').hidden = true;
}
function invalidate() {
  clearTimeout(timer);
  clearRun();
  return ++version;
}
function signedIn(active) {
  el('workspace').hidden = el('logout').hidden = !active;
  el('login').hidden = active || !(config?.issuer && config.public_key);
  el('external').hidden = active || !el('login').hidden;
}
function signOut(message) {
  invalidate();
  session = refresh = null;
  selectedAgent = '';
  sessionStorage.removeItem(sessionKey);
  history.replaceState(null, '', location.pathname);
  for (const id of levels) { selection[id] = ''; el(id).replaceChildren(); }
  signedIn(false);
  el('notice').textContent = message;
}
async function exchange(grant, body) {
  const result = await fetch(config.issuer + '/token?grant_type=' + grant, {
    method:'POST', headers:{apikey:config.public_key, 'Content-Type':'application/json'},
    body:JSON.stringify(body), signal:AbortSignal.timeout(20000)
  });
  if (!result.ok) throw Object.assign(new Error('Sign-in failed. Check your credentials.'), {status:result.status});
  const value = await result.json();
  if (!value.access_token || !value.refresh_token || !(value.expires_in > 0)) throw new Error('Incomplete sign-in response.');
  return {auth_url:config.issuer, access_token:value.access_token, refresh_token:value.refresh_token,
    expires:Date.now()+value.expires_in*1000, user:value.user};
}
async function accessToken() {
  const previous = session;
  if (!previous) throw new Error('Sign in to open the facility.');
  if (previous.refresh_token && previous.expires < Date.now()+30000) {
    if (!refresh) {
      const pending = exchange('refresh_token', {refresh_token:previous.refresh_token}).then(next => {
        if (session !== previous) throw new Error('Session changed.');
        session = next;
        sessionStorage.setItem(sessionKey, JSON.stringify(next));
      }).finally(() => { if (refresh === pending) refresh = null; });
      refresh = pending;
    }
    await refresh;
  }
  return session.access_token;
}
async function read(path) {
  const token = await accessToken();
  const res = await fetch(path, {headers:{Authorization:'Bearer '+token}, cache:'no-store', signal:AbortSignal.timeout(20000)});
  if (!res.ok) throw Object.assign(new Error('Research service returned HTTP '+res.status+'.'), {status:res.status});
  return res.json();
}
async function pages(path, scope) {
  const url = new URL(path, location.origin);
  url.searchParams.set('limit', '100');
  const items = [];
  let page;
  do {
    page = await read(url);
    if (scope !== version) return [];
    items.push(...page.items);
    if (page.next_cursor) url.searchParams.set('cursor', page.next_cursor);
  } while (page.next_cursor);
  return items;
}
function saveSelection() {
  const params = new URLSearchParams();
  for (const key of levels) if (selection[key]) params.set(key, selection[key]);
  history.replaceState(null, '', location.pathname + (params.size ? '?'+params : ''));
}
function station(title, label, state, select) {
  const card = document.createElement(select ? 'button' : 'article');
  card.className = 'station';
  card.dataset.state = state;
  const heading = document.createElement('strong');
  heading.textContent = title;
  const caption = document.createElement('small');
  caption.textContent = label;
  card.append(heading, caption);
  if (select) card.onclick = select;
  return card;
}
function runPath() {
  return '/v1/research/investigations/'+encodeURIComponent(selection.investigation)+'/runs/'+encodeURIComponent(selection.run);
}
function failure(error, scope) {
  if (scope !== version) return;
  if (error.status === 401) { signOut('Your session ended. Sign in again.'); return; }
  clearRun();
  el('notice').textContent = error.message;
}
function showRecordedEvent() {
  const slider = el('playhead');
  slider.disabled = dispatchEvents.length < 2;
  slider.max = String(Math.max(0, dispatchEvents.length - 1));
  const index = replaySequence === null ? dispatchEvents.length - 1 :
    dispatchEvents.findIndex(event => event.sequence === replaySequence);
  const event = dispatchEvents[index];
  const track = el('track');
  track.hidden = !event;
  if (!event) {
    el('detail').textContent = 'No recorded event available.';
    return;
  }
  slider.value = String(index);
  track.dataset.position = event.state === 'queued' ? 'queue' :
    event.state === 'leased' ? 'worker' : 'outcome';
  track.dataset.state = event.state;
  const title = document.createElement('strong');
  title.textContent = event.kind.replaceAll('_',' ');
  const description = document.createElement('p');
  description.textContent = 'Event '+event.sequence+' · '+event.state+' · '+event.observed_at;
  const evidence = document.createElement('code');
  evidence.textContent = event.result_digest || 'No result digest recorded at this event.';
  el('detail').replaceChildren(title, description, evidence);
}
el('playhead').oninput = () => {
  const event = dispatchEvents[Number(el('playhead').value)];
  if (event) { replaySequence = event.sequence; showRecordedEvent(); }
};
el('live').onclick = () => { replaySequence = null; showRecordedEvent(); };
async function showRun(scope) {
  if (!selection.run || scope !== version) return;
  const path = runPath();
  try {
    const [run, graph, agents, recent] = await Promise.all([
      read(path), read(path+'/task-graph'), pages(path+'/remote-dispatches', scope), read(path+'/events')
    ]);
    let batch = recent.events;
    const events = [...batch];
    while (batch.length === 100 && scope === version) {
      batch = (await read(path+'/events?after='+batch.at(-1).sequence)).events;
      events.push(...batch);
    }
    if (scope !== version) return;
    el('stages').replaceChildren(...graph.nodes.map(n => station(n.operation.replaceAll('_',' '), n.state, n.state)));
    const focused = document.activeElement?.dataset.dispatch;
    const buttons = agents.map(a => {
      const button = station(a.capability_id, a.state+' · '+a.agent_id, a.state, () => {
        selectedAgent = a.id;
        replaySequence = null;
        clearTimeout(timer);
        el('inspector').hidden = true;
        return showRun(++version);
      });
      button.dataset.dispatch = a.id;
      button.setAttribute('aria-pressed', String(selectedAgent === a.id));
      return button;
    });
    el('agents').replaceChildren(...buttons);
    if (focused) buttons.find(button => button.dataset.dispatch === focused)?.focus({preventScroll:true});
    if (!agents.length) el('agents').textContent = 'No agent has been assigned to this run.';
    el('activity').replaceChildren(...events.map(e => {
      const item = document.createElement('li');
      item.textContent = e.sequence+' · '+e.type;
      return item;
    }));
    el('notice').textContent = run.state.replaceAll('_',' ')+' · '+run.stage;
    if (selectedAgent && agents.some(a => a.id === selectedAgent)) {
      const agentPath = path+'/remote-dispatches/'+encodeURIComponent(selectedAgent);
      let cursor = 0, history = [];
      do {
        const page = await read(agentPath+'/events?limit=100&after='+cursor);
        if (scope !== version) return;
        history.push(...page.items);
        cursor = page.next_after;
      } while (cursor !== null);
      dispatchEvents = history;
      showRecordedEvent();
      el('inspector').hidden = false;
    }
  } catch (error) { failure(error, scope); }
  if (scope === version && session) timer = setTimeout(() => showRun(scope), 5000);
}
async function loadFrom(index) {
  const scope = invalidate();
  selectedAgent = '';
  replaySequence = null;
  const paths = [
    () => '/v1/organizations',
    () => '/v1/research/projects?organization_id='+encodeURIComponent(selection.organization),
    () => '/v1/research/investigations?project_id='+encodeURIComponent(selection.project),
    () => '/v1/research/investigations/'+encodeURIComponent(selection.investigation)+'/runs'
  ];
  for (const key of levels.slice(index)) { el(key).replaceChildren(); el(key).disabled = true; }
  try {
    for (let i=index; i<levels.length; i++) {
      const key = levels[i], items = await pages(paths[i](), scope);
      if (scope !== version) return;
      if (!items.length) {
        for (const rest of levels.slice(i)) selection[rest] = '';
        el('notice').textContent = 'No accessible '+key+' records.';
        saveSelection();
        return;
      }
      const menu = el(key);
      for (const data of items) menu.add(new Option(data.name || data.question || data.state+' · '+data.id, data.id));
      menu.value = items.some(item => item.id === selection[key]) ? selection[key] : items[0].id;
      selection[key] = menu.value;
      menu.disabled = false;
    }
    saveSelection();
    await showRun(scope);
  } catch (error) { failure(error, scope); }
}
for (const [index,key] of levels.entries()) el(key).onchange = () => {
  selection[key] = el(key).value;
  for (const rest of levels.slice(index+1)) selection[rest] = '';
  loadFrom(index+1);
};
el('logout').onclick = () => signOut('Signed out.');
async function login(event) {
  event.preventDefault();
  const form = event.currentTarget, button = form.querySelector('button');
  button.disabled = true;
  try {
    session = form.id === 'external' ? {access_token:el('credential').value.trim()} :
      await exchange('password', {email:el('email').value, password:el('password').value});
    if (session.refresh_token) sessionStorage.setItem(sessionKey, JSON.stringify(session));
    form.reset();
    signedIn(true);
    await loadFrom(0);
  } catch (error) { el('notice').textContent = error.message; }
  finally { button.disabled = false; }
}
el('login').onsubmit = el('external').onsubmit = login;
try {
  config = await (await fetch('/facility/config', {cache:'no-store'})).json();
  const saved = JSON.parse(sessionStorage.getItem(sessionKey) || 'null');
  if (config.issuer && saved?.auth_url === config.issuer && saved.access_token && saved.refresh_token) session = saved;
  signedIn(Boolean(session));
  const query = new URLSearchParams(location.search);
  for (const key of levels) selection[key] = query.get(key) || '';
  if (session) {
    await loadFrom(0);
  } else el('notice').textContent = 'Sign in to inspect research runs.';
} catch (error) { el('notice').textContent = error.message; }
