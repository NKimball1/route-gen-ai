// Exercise the shipped browser controller with a minimal DOM/network adapter.
// Run: node --test tests/frontend.test.cjs
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');

async function browser(onLoad, stored = {}) {
  const nodes = new Map();
  function element() {
    return {value: '', textContent: '', disabled: false, hidden: true, style: {}, dataset: {},
      classList: {add() {}, remove() {}, toggle() {}}, focus() {},
      listeners: {}, addEventListener(type, fn) {this.listeners[type] = fn;},
      appendChild() {}, append() {}, click() {}, querySelector() {return element();}};
  }
  const calls = [], prompts = [], values = new Map(Object.entries(stored));
  let respond = onLoad || (async () => ({ok: true, status: 200, json: async () => ({current: null, candidates: []})}));
  const map = {views: [], tiles: [], setView(...view) {this.views.push(view); return this;}, removeLayer() {}, fitBounds() {}};
  const context = vm.createContext({
    document: {getElementById(id) {if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id);},
      querySelectorAll() {return [];}, createElement: element},
    localStorage: {getItem: key => values.get(key) || null, setItem: (key, value) => values.set(key, value)},
    crypto: {randomUUID: () => 'test-session'},
    L: {map: () => map, tileLayer: (...args) => {map.tiles.push(args); return {addTo() {}};},
      polyline: () => ({addTo() {}, setStyle() {}, bringToFront() {},
        getBounds() {return {extend() {return this;}};}})},
    fetch: async (...args) => {calls.push(args); return respond(...args);},
    FormData, URL, Date, Promise, Uint8Array,
    prompt: question => {prompts.push(question); return 'new-invite';}, alert() {},
    setTimeout: callback => setImmediate(callback),
  });
  vm.runInContext(source, context);
  await new Promise(resolve => setImmediate(resolve));
  const loaded = calls.splice(0);
  return {context, nodes, calls, loaded, prompts, values, map, response: fn => {respond = fn;}};
}

test('an explicit-address request works without a saved start', async () => {
  const app = await browser();
  app.nodes.get('ask').value = '20 mile loop from a public landmark';
  vm.runInContext("document.getElementById('intent').value = 'route'", app.context);
  app.response(async url => ({ok: true, status: 200, json: async () =>
    url === '/api/ask' ? {job: 'j'} : url.startsWith('/api/job/')
      ? {status: 'done', result: {ok: true, summary: 'Done', candidates: []}}
      : {current: null}}));
  await vm.runInContext('send()', app.context);
  const request = app.calls.find(([url]) => url === '/api/ask');
  assert.ok(request);
  assert.equal(JSON.parse(request[1].body).start, null);
  assert.equal(JSON.parse(request[1].body).intent, 'route');
  assert.equal(app.nodes.get('go').disabled, false);
});

test('a missing job stops polling and releases controls', async () => {
  const app = await browser();
  app.nodes.get('ask').value = 'edit my ride';
  app.response(async url => url === '/api/ask'
    ? {ok: true, status: 200, json: async () => ({job: 'missing'})}
    : {ok: false, status: 404, json: async () => ({error: 'no such job'})});
  await vm.runInContext('send()', app.context);
  assert.equal(app.calls.filter(([url]) => url.includes('/api/job/')).length, 1);
  assert.equal(app.nodes.get('go').disabled, false);
  assert.equal(app.nodes.get('banner').textContent, 'no such job');
});

test('all API reads carry session credentials and invite retry uses the new code', async () => {
  const app = await browser();
  let first = true;
  app.response(async () => {
    if (first) {first = false; return {ok: false, status: 401};}
    return {ok: true, status: 200};
  });
  await vm.runInContext("apiFetch('/api/gpx?path=owned')", app.context);
  assert.equal(app.calls[1][1].headers['X-Session-Id'], 'test-session');
  assert.equal(app.calls[1][1].headers['X-Invite-Code'], 'new-invite');
  assert.equal(app.values.get('rg_invite'), 'new-invite');
});

// Live 10-14: a rejected API key failed every plain-English request while the
// page gave no hint until a request had been typed and waited on.
function healthSays(health) {
  return async url => url === '/api/health'
    ? {ok: false, status: 503, json: async () => health}
    : {ok: true, status: 200, json: async () => ({current: null, candidates: []})};
}

test('a rejected API key is flagged as soon as the page loads', async () => {
  const app = await browser(healthSays({ok: false, brouter: 'up', parser: 'key_rejected'}));
  const banner = app.context.document.getElementById('banner');
  assert.match(banner.textContent, /Plain-English requests won't work/);
  assert.match(banner.textContent, /API key was rejected/);
  assert.equal(banner.className, 'warn');
});

test('a stopped routing engine is flagged as soon as the page loads', async () => {
  const app = await browser(healthSays({ok: false, brouter: 'down', parser: 'ok'}));
  assert.match(app.context.document.getElementById('banner').textContent, /routing engine \(BRouter\) is down/);
});

test('a healthy server leaves the banner empty', async () => {
  const app = await browser(healthSays({ok: true, brouter: 'up', parser: 'ok'}));
  assert.equal(app.context.document.getElementById('banner').textContent, '');
});

// Live 10-23: Enter in the start box, and the Set button, each also fire
// 'change' (the box commits or loses focus), so every start was looked up
// twice -- two rate-limit slots and two rounds of Nominatim requests.
function geocodes(app) {
  return app.calls.filter(([url]) => url.startsWith('/api/geocode')).length;
}
const PLACE = {ok: true, status: 200, json: async () => ({lat: 43.07, lon: -89.38, name: 'Monona Terrace'})};

test('one lookup per start even when two handlers fire for it', async () => {
  const app = await browser();
  app.response(async () => PLACE);
  await Promise.all([vm.runInContext("applyStart('Monona Terrace, Madison WI')", app.context),
                     vm.runInContext("applyStart('Monona Terrace, Madison WI')", app.context)]);
  assert.equal(geocodes(app), 1);
  assert.equal(app.values.get('rg_start'), 'Monona Terrace, Madison WI');
});

test('a different start, or the same one later, is still looked up', async () => {
  const app = await browser();
  app.response(async () => PLACE);
  await Promise.all([vm.runInContext("applyStart('Monona Terrace, Madison WI')", app.context),
                     vm.runInContext("applyStart('Olbrich Gardens, Madison WI')", app.context)]);
  await vm.runInContext("applyStart('Monona Terrace, Madison WI')", app.context);
  assert.equal(geocodes(app), 3);
});

// The lookup's match was thrown away: typing "Springfield" moved the map
// to one of a dozen Springfields without saying which.
test('setting a start says which place it found', async () => {
  const app = await browser();
  app.response(async () => ({ok: true, status: 200, json: async () =>
    ({lat: 39.8, lon: -89.6, name: 'Springfield, Sangamon County, Illinois, United States'})}));
  app.nodes.get('start').value = 'Springfield';
  await app.nodes.get('setstart').onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(app.context.document.getElementById('banner').textContent,
               'Start: Springfield, Sangamon County, Illinois, United States');
});

test('a start looked up on load stays quiet', async () => {
  const app = await browser(async () => PLACE, {rg_start: 'Monona Terrace, Madison WI'});
  assert.equal(app.context.document.getElementById('banner').textContent, '');
});


// A poll that got no answer at all (fetch rejects: Wi-Fi drop, phone
// switching networks) ended the wait for good: error banner, controls
// released, while the job ran on -- the rider could neither see its result
// nor send another request ("already running"). Spot searches take minutes.
function blipsThenDone(blips) {
  let polls = 0;
  return async url => {
    if (url === '/api/ask') return {ok: true, status: 200, json: async () => ({job: 'j'})};
    if (url.startsWith('/api/job/') && ++polls <= blips) throw new TypeError('Failed to fetch');
    return {ok: true, status: 200, json: async () => url.startsWith('/api/job/')
      ? {status: 'done', log: 'ok', result: {ok: true, summary: 'Found 3 spots', candidates: []}}
      : {current: null, candidates: []}};
  };
}

test('a dropped poll is retried instead of abandoning the running job', async () => {
  const app = await browser();
  app.nodes.get('ask').value = '4x10 at threshold';
  app.response(blipsThenDone(3));
  await vm.runInContext('send()', app.context);
  assert.equal(app.calls.filter(([url]) => url.startsWith('/api/job/')).length, 4);
  assert.equal(app.nodes.get('banner').textContent, 'Found 3 spots');
  assert.equal(app.nodes.get('go').disabled, false);
});

test('a server that stays unreachable is given up on, with the reason', async () => {
  const app = await browser();
  app.nodes.get('ask').value = '4x10 at threshold';
  app.response(blipsThenDone(Infinity));
  await vm.runInContext('send()', app.context);
  const polls = app.calls.filter(([url]) => url.startsWith('/api/job/')).length;
  assert.equal(polls, vm.runInContext('POLL_MISS_LIMIT', app.context) + 1);
  assert.match(app.nodes.get('banner').textContent, /Lost contact with the server/);
  assert.equal(app.nodes.get('go').disabled, false);
});

// Undo moves the selection back one version and there is no redo: the
// handler never marked the page busy, so a second press while the first
// was in flight, or the second click of a double-click, undid two
// versions and left the newer one out of reach.
function undos(app) {
  return app.calls.filter(([url]) => url === '/api/undo').length;
}
const UNDONE = {ok: true, status: 200, json: async () =>
  ({kind: 'edit', ok: true, summary: 'Undone - back to loop.gpx.', candidates: [], current: null})};

test('a second Undo while the first is in flight is ignored', async () => {
  const app = await browser();
  app.response(async () => UNDONE);
  const undo = app.nodes.get('undobtn');
  await Promise.all([undo.onclick({detail: 1}), undo.onclick({detail: 1})]);
  assert.equal(undos(app), 1);
  assert.equal(undo.disabled, false);
});

test('the second click of a double-click does not undo again', async () => {
  const app = await browser();
  app.response(async () => UNDONE);
  const undo = app.nodes.get('undobtn');
  await undo.onclick({detail: 1});
  await undo.onclick({detail: 2});
  await undo.onclick({detail: 0});     // keyboard: Enter/Space on the button
  assert.equal(undos(app), 2);
});


// Every page load looked the saved start up again just to centre the map:
// a slot of the hourly lookup limit each time, and an error banner on load
// whenever Nominatim was down or the limit was reached.
const STARTED = {rg_start: 'Monona Terrace, Madison WI', rg_start_at: '[43.07,-89.38]'};

test('a saved start is placed on the map without looking it up again', async () => {
  const app = await browser(async () => PLACE, STARTED);
  assert.equal(app.loaded.filter(([url]) => url.startsWith('/api/geocode')).length, 0);
  assert.equal(JSON.stringify(app.map.views.at(-1)), '[[43.07,-89.38],11]');
  assert.equal(app.nodes.get('start').value, 'Monona Terrace, Madison WI');
});

test("a lookup outage on load is not the rider's problem when the start is saved", async () => {
  const app = await browser(async url => url.startsWith('/api/geocode')
    ? {ok: false, status: 503, json: async () => ({error: 'Address lookup is temporarily unavailable.'})}
    : {ok: true, status: 200, json: async () => ({current: null, candidates: []})}, STARTED);
  assert.equal(app.context.document.getElementById('banner').textContent, '');
});

test('a start saved before coordinates were kept is looked up once, then kept', async () => {
  const app = await browser(async () => PLACE, {rg_start: 'Monona Terrace, Madison WI'});
  assert.equal(app.loaded.filter(([url]) => url.startsWith('/api/geocode')).length, 1);
  assert.equal(app.values.get('rg_start_at'), '[43.07,-89.38]');
});

test('damaged saved coordinates fall back to a lookup', async () => {
  const app = await browser(async () => PLACE, {...STARTED, rg_start_at: '[43.07,"x"]'});
  assert.equal(app.loaded.filter(([url]) => url.startsWith('/api/geocode')).length, 1);
});


// "Refresh to see its result", the page advised -- but a refreshed page
// never learned a job was running: no log, no Cancel, and new requests
// refused as "already running" until the job ended unseen.
const settle = async (ticks = 10) => { for (let i = 0; i < ticks; i++) await new Promise(r => setImmediate(r)); };

test('a page loaded mid-request picks the running job back up', async () => {
  const app = await browser(async url => url === '/api/running'
    ? {ok: true, status: 200, json: async () => ({job: 'j'})}
    : url.startsWith('/api/job/')
      ? {ok: true, status: 200, json: async () => ({status: 'done', log: 'found 3 spots',
          result: {ok: true, summary: 'Found 3 interval spots.', candidates: []}})}
      : {ok: true, status: 200, json: async () => ({current: null, candidates: []})});
  await settle();
  assert.ok([...app.loaded, ...app.calls].some(([url]) => url === '/api/job/j'));
  assert.equal(app.nodes.get('banner').textContent, 'Found 3 interval spots.');
  assert.equal(app.nodes.get('log').textContent, 'found 3 spots');
  assert.equal(app.nodes.get('go').disabled, false);
});

test('a page loaded with nothing running stays idle', async () => {
  const app = await browser(async url => ({ok: true, status: 200, json: async () =>
    url === '/api/running' ? {job: null} : {current: null, candidates: []}}));
  await settle();
  assert.ok(app.loaded.some(([url]) => url === '/api/running'));
  assert.ok(![...app.loaded, ...app.calls].some(([url]) => url.startsWith('/api/job/')));
  assert.equal(app.nodes.get('go').disabled, false);
});


// An invite-gated server answers 401 to every request the page sends on
// load at once (/api/current, /api/running, a saved start's lookup), and
// each one asked for the invite code: two or three prompts in a row.
function inviteGate(code = 'new-invite') {
  return async (url, options = {}) => ((options.headers || {})['X-Invite-Code'] === code
    ? {ok: true, status: 200, json: async () => ({current: null, candidates: [], job: null})}
    : {ok: false, status: 401, json: async () => ({detail: 'invite code required'})});
}

test('a first visit to an invite-gated server asks for the code once', async () => {
  const app = await browser(inviteGate(), {rg_start: 'Monona Terrace, Madison WI'});
  await settle();
  assert.equal(app.prompts.length, 1);
  assert.equal(app.values.get('rg_invite'), 'new-invite');
  const retried = [...app.loaded, ...app.calls].filter(([, options = {}]) => (options.headers || {})['X-Invite-Code'] === 'new-invite');
  assert.ok(retried.some(([url]) => url === '/api/current') && retried.some(([url]) => url === '/api/running'));
});

test('a wrong saved code is still asked about again', async () => {
  const app = await browser(inviteGate(), {rg_invite: 'stale-code'});
  await settle();
  assert.equal(app.prompts.length, 1);
  assert.equal(app.values.get('rg_invite'), 'new-invite');
});


// Every result on screen read the selected route twice: drawing the results
// fetched /api/current, and so did whoever drew them, straight after.
const ROUTES = {current: 'loop.gpx', candidates: [{gpx: 'loop.gpx', label: 'Loop', latlngs: [[43.07, -89.38]]}]};
function currentReads(app) {
  return app.calls.filter(([url, options]) => url === '/api/current' && !(options && options.method)).length;
}
function answering(extra = {}) {
  return async url => ({ok: true, status: 200, json: async () =>
    url === '/api/ask' ? {job: 'j'}
      : url.startsWith('/api/job/') ? {status: 'done', result: {ok: true, summary: 'Done', ...ROUTES}}
      : url === '/api/running' ? {job: null}
      : url === '/api/upload' || url === '/api/undo' ? {ok: true, summary: 'Done', ...ROUTES, ...extra}
      : ROUTES});
}

test('a page load with routes on screen reads the selection once', async () => {
  const app = await browser(answering());
  await settle();
  assert.equal(currentReads({calls: app.loaded.concat(app.calls)}), 1);
});

test('a finished request reads the selection once', async () => {
  const app = await browser(answering());
  await settle();
  app.calls.splice(0);
  app.nodes.get('ask').value = '20 mile loop';
  await vm.runInContext('send()', app.context);
  await settle();
  assert.equal(currentReads(app), 1);
});

test('an undo reads the selection once', async () => {
  const app = await browser(answering());
  await settle();
  app.calls.splice(0);
  await app.nodes.get('undobtn').onclick({detail: 1});
  await settle();
  assert.equal(currentReads(app), 1);
});

test('an upload still reads the new selection', async () => {
  const app = await browser(answering());
  await settle();
  app.calls.splice(0);
  app.nodes.get('gpxfile').files = [new Blob(['<gpx/>'])];
  await app.nodes.get('gpxfile').onchange();
  await settle();
  assert.equal(currentReads(app), 1);
});


// A file over the server's limit was sent whole before the server said no:
// a ride video picked by mistake meant minutes of uploading on a phone.
test('a file over the upload limit is refused before it is sent', async () => {
  const app = await browser(answering());
  await settle();
  app.calls.splice(0);
  const input = app.nodes.get('gpxfile');
  input.files = [new Blob([new Uint8Array(8 * 1024 * 1024 + 1)])];
  await input.onchange();
  assert.equal(app.calls.filter(([url]) => url === '/api/upload').length, 0);
  assert.equal(app.nodes.get('banner').textContent, 'File too large (8 MB max).');
  assert.equal(app.nodes.get('uploadbtn').disabled, false);
});

test('a file at the upload limit is still sent', async () => {
  const app = await browser(answering());
  await settle();
  app.calls.splice(0);
  app.nodes.get('gpxfile').files = [new Blob([new Uint8Array(8 * 1024 * 1024)])];
  await app.nodes.get('gpxfile').onchange();
  assert.equal(app.calls.filter(([url]) => url === '/api/upload').length, 1);
});

// A downloaded GPX is named for the ride: the ids that keep names on disk
// unique (an edit carries its parent's and its own) stay out of Downloads.
test('the gpx link saves the file without its storage ids', async () => {
  const app = await browser();
  const created = [];
  app.context.document.createElement = () => {
    const node = {style: {}, dataset: {}, append() {}, appendChild() {}, click() {}, querySelector() {return {};}};
    created.push(node); return node;
  };
  app.context.Blob = Blob;
  const gpx = 'output/sessions/s/route_40mi_ride_1_loop_brouter_' + '3f'.repeat(16) + '_edit_' + '9b'.repeat(16) + '.gpx';
  vm.runInContext(`showResult(${JSON.stringify({candidates: [{gpx, label: 'Loop', latlngs: [[43.07, -89.38]]}]})})`, app.context);
  app.response(async () => ({ok: true, status: 200, blob: async () => new Blob(['<gpx/>'])}));
  const link = created.find(node => node.textContent === 'gpx');
  await link.onclick({preventDefault() {}, stopPropagation() {}});
  const saved = created.find(node => node.download);
  assert.equal(saved.download, 'route_40mi_ride_1_loop_brouter_edit.gpx');
});

// A candidate shows itself on the map from the keyboard too: its label is a
// real button (the click reaches the row), and Select is still the one that
// selects, not the first button in the row.
test('a candidate can be shown and selected without a mouse', async () => {
  const app = await browser();
  const created = [];
  app.context.document.createElement = tag => {
    const node = {tag, style: {}, dataset: {}, append() {}, appendChild() {}, click() {},
      querySelector() {return created.find(n => n.tag === 'button');}};
    created.push(node); return node;
  };
  vm.runInContext(`showResult(${JSON.stringify(ROUTES)})`, app.context);
  const label = created.find(node => node.className === 'label');
  assert.equal(label.tag, 'button');
  assert.equal(label.type, 'button');
  app.calls.splice(0);
  await created.find(node => node.textContent === 'select').onclick({stopPropagation() {}});
  assert.deepEqual(app.calls.map(([url]) => url).slice(0, 1), ['/api/current']);
});

// The shortcut the page promises: Ctrl+Enter or Cmd+Enter sends, a plain
// Enter is left to start a new line in the request.
test('ctrl or cmd with Enter sends the request; Enter alone does not', async () => {
  const app = await browser();
  const ask = app.nodes.get('ask');
  ask.value = 'give me a 20 mile loop from the Capitol';
  const asks = () => app.calls.filter(([url]) => url === '/api/ask').length;
  ask.listeners.keydown({key: 'Enter'});
  assert.equal(asks(), 0);
  ask.listeners.keydown({key: 'Enter', ctrlKey: true});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(asks(), 1);
});

// The header names the selected route; its path holds the session id,
// which is the key to the rider's routes.
test('the header names the selected route, not its path', async () => {
  const app = await browser(async () => ({ok: true, status: 200, json: async () => (
    {current: 'output/sessions/f0e1d2c3/upload_Lake_Loop_' + 'af'.repeat(16) + '.gpx',
     title: 'Lake Loop', candidates: []})}));
  assert.equal(app.nodes.get('current').textContent, 'selected route: Lake Loop');
});

// The gpx control carries no address: its path holds the session id, which
// a hover shows in the status bar and "Copy link address" hands out -- and
// the address alone can't download (it needs the session header).
test('the gpx control downloads without showing a link to the session', async () => {
  const app = await browser();
  const created = [];
  app.context.document.createElement = tag => {
    const node = {tag, style: {}, dataset: {}, append() {}, appendChild() {}, click() {}, querySelector() {return {};}};
    created.push(node); return node;
  };
  app.context.Blob = Blob;
  const gpx = 'output/sessions/f0e1d2c3/loop_' + '3f'.repeat(16) + '.gpx';
  vm.runInContext(`showResult(${JSON.stringify({candidates: [{gpx, label: 'Loop', latlngs: [[43.07, -89.38]]}]})})`, app.context);
  const control = created.find(node => node.textContent === 'gpx');
  assert.equal(control.tag, 'button');
  assert.equal(control.type, 'button');
  assert.equal(control.href, undefined);
  app.response(async () => ({ok: true, status: 200, blob: async () => new Blob(['<gpx/>'])}));
  app.calls.splice(0);
  await control.onclick({preventDefault() {}, stopPropagation() {}});
  assert.equal(app.calls[0][0], '/api/gpx?path=' + encodeURIComponent(gpx));
  assert.equal(created.find(node => node.download).download, 'loop.gpx');
});

test('the map credits OpenStreetMap contributors with a link to the licence', async () => {
  // OSM's tiles and data are ODbL: the attribution names the contributors
  // and links to openstreetmap.org/copyright (it read only "(c) OpenStreetMap").
  const app = await browser();
  const [[url, options]] = app.map.tiles;
  assert.match(url, /tile\.openstreetmap\.org/);
  assert.match(options.attribution, /<a href="https:\/\/www\.openstreetmap\.org\/copyright">OpenStreetMap<\/a> contributors/);
});
