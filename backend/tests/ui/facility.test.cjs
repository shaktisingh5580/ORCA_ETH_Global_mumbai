/* Purpose: exercise the P08 facility through its actual session, selection and replay handlers.
   Behavior: supply isolated authorized HTTP responses and check that replay performs no writes.
   Refs: main_implementation plan.md P05/P08/P09 and api design.md §17.1. Phase: P08/P09. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(id) { this.id = id; this.dataset = {}; this.children = []; }
  replaceChildren(...items) { this.children = items; }
  append(...items) { this.children.push(...items); }
  add(item) { this.children.push(item); }
  setAttribute(key, value) { this[key] = value; }
}

test('facility restores the selected run, inspects its agent and replays only recorded transitions', async () => {
  const folder = path.resolve(__dirname, '../../src/orca/api/facility');
  const html = fs.readFileSync(path.join(folder, 'index.html'), 'utf8');
  const elements = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(m => [m[1], new Element(m[1])]));
  const get = id => elements.get(id);
  const events = [
    {sequence:1, kind:'queued', state:'queued', observed_at:'09:00'},
    {sequence:2, kind:'completed', state:'completed', result_digest:'sha256:test', observed_at:'09:01'},
  ];
  const run = '/v1/research/investigations/study/runs/selected';
  const responses = new Map([
    ['/facility/config', {issuer:'https://auth.example', public_key:'public'}],
    ['/v1/organizations', {items:[{id:'org',name:'Institution'}]}],
    ['/v1/research/projects', {items:[{id:'project',name:'Study group'}]}],
    ['/v1/research/investigations', {items:[{id:'study',question:'Compare samples'}]}],
    ['/v1/research/investigations/study/runs', {items:[{id:'first',state:'QUEUED'},{id:'selected',state:'RUNNING'}]}],
    [run, {state:'RUNNING',stage:'science'}],
    [run+'/task-graph', {nodes:[{operation:'scientific_method',state:'pending'}]}],
    [run+'/remote-dispatches', {items:[{id:'dispatch',agent_id:'analyst',capability_id:'mean',state:'completed'}]}],
    [run+'/events', {events:[{sequence:1,type:'run.queued'}]}],
    [run+'/remote-dispatches/dispatch/events', {items:events,next_after:null}],
  ]);
  const context = {
    document:{getElementById:get, createElement:id => new Element(id)},
    fetch:async (input, options) => {
      const {pathname} = new URL(input, 'https://orca.example');
      assert.equal(options?.method ?? 'GET', 'GET');
      if (pathname.startsWith('/v1/')) assert.equal(options.headers.Authorization, 'Bearer example');
      assert.ok(responses.has(pathname), pathname);
      return {ok:true,json:async () => responses.get(pathname)};
    },
    location:{origin:'https://orca.example',pathname:'/facility',search:'?run=selected'},
    history:{replaceState(){}},
    sessionStorage:{getItem:() => JSON.stringify({auth_url:'https://auth.example',access_token:'example',
      refresh_token:'refresh',expires:Date.now()+120000}), removeItem(){}},
    URL, URLSearchParams, AbortSignal, Option:class {}, setTimeout(){}, clearTimeout(){},
  };
  const script = fs.readFileSync(path.join(folder,'facility.js'),'utf8');
  await vm.runInNewContext('(async () => {'+script+'\n})()', context);
  assert.equal(get('notice').textContent, 'RUNNING · science');
  await get('agents').children[0].onclick();
  assert.equal(get('inspector').hidden, false);
  assert.equal(get('track').dataset.position, 'outcome');
  assert.equal(get('detail').children[2].textContent, 'sha256:test');
  get('playhead').value = '0';
  get('playhead').oninput();
  assert.equal(get('track').dataset.position,'queue');
  assert.doesNotMatch(get('detail').children[2].textContent,/sha256/);
  get('live').onclick();
  assert.equal(get('track').dataset.position,'outcome');
  get('logout').onclick();
  assert.equal(get('workspace').hidden,true);
  assert.equal(get('detail').children.length,0);
});
