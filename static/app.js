const COLORS = ['#ff6b35','#22b8cf','#94d82d','#fcc419','#e599f7','#ff8787',
                '#74c0fc','#63e6be'];
const map = L.map('map').setView([39.5, -95.0], 4);  // neutral until a start is set
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',
            {attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);
let candLayers = [];   // [{gpx, casing, line}]
let currentPath = null;
let currentTitle = null;  // what the header shows: the path holds the session id

// per-browser session id: isolates this user's routes and current-route
// state from everyone else's on a shared server
function makeSid() {
  if (crypto.randomUUID) return crypto.randomUUID();  // needs secure context
  const a = new Uint8Array(16);
  crypto.getRandomValues(a);
  return Array.from(a, b => b.toString(16).padStart(2, '0')).join('');
}
let SID = localStorage.getItem('rg_sid');
if (!SID) { SID = makeSid(); localStorage.setItem('rg_sid', SID); }
function hdrs() {
  const h = {'Content-Type': 'application/json', 'X-Session-Id': SID};
  const inv = localStorage.getItem('rg_invite');
  if (inv) h['X-Invite-Code'] = inv;
  return h;
}
const POLL_INTERVAL_MS = 1200;
// The server's upload limit (api.UPLOAD_MAX_MB; a test keeps them equal).
// Checked here so a file over it isn't sent whole just to be refused.
const UPLOAD_MAX_MB = 8;
const JOB_WAIT_LIMIT_MS = 30 * 60 * 1000;
// Polls in a row that may get no answer at all (Wi-Fi drop, phone switching
// networks) before the wait is given up: about half a minute.
const POLL_MISS_LIMIT = 25;
let sending = false;

async function apiFetch(url, options = {}) {
  const headers = {...hdrs(), ...(options.headers || {})};
  if (options.body instanceof FormData) delete headers['Content-Type'];
  let response = await fetch(url, {...options, headers});
  if (response.status === 401) {
    // The page sends several requests at once on load; each gets a 401.
    // The first asks; the rest retry with the code it stored instead of
    // asking again. A code that was itself refused is asked about anew.
    const sent = headers['X-Invite-Code'] || null;
    const stored = localStorage.getItem('rg_invite');
    const code = stored && stored !== sent ? stored : prompt('This server needs an invite code:');
    if (code) {
      localStorage.setItem('rg_invite', code);
      headers['X-Invite-Code'] = code;
      response = await fetch(url, {...options, headers});
    }
  }
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.error || (typeof error.detail === 'string' ? error.detail : null) || `Request failed (${response.status}).`);
  }
  return response;
}

function reportError(error) { banner(error.message || String(error), false); }
function setBusy(busy) {
  sending = busy;
  ['go','uploadbtn','undobtn'].forEach(id => document.getElementById(id).disabled = busy);
  document.querySelectorAll('.selbtn').forEach(button => button.disabled = busy);
}


const norm = p => (p || '').replaceAll('\\\\', '/').replaceAll('\\', '/');
// The ride's name without the ids that keep names on disk unique (an edit
// carries its parent's and its own); routes/storage.py's without_ids() matches.
const downloadName = p => norm(p).split('/').pop().replace(/_[0-9a-f]{32}(?=[_.])/g, '');

function banner(msg, ok) {
  const b = document.getElementById('banner');
  b.textContent = msg || '';
  b.className = !msg ? '' :
    (ok === 'partial' ? 'warn' : ok === false ? 'bad' : 'ok');
}

function restyleLines() {
  candLayers.forEach(c => {
    const sel = norm(c.gpx) === norm(currentPath);
    // selected stays fully visible; the rest fade back out of the way
    c.line.setStyle({opacity: sel ? 0.95 : 0.28, weight: sel ? 6 : 4});
    c.casing.setStyle({opacity: sel ? 0.55 : 0.08});
    if (sel) { c.casing.bringToFront(); c.line.bringToFront(); }
  });
}

async function refreshCurrent() {
  const r = await apiFetch('/api/current').then(r => r.json());
  currentPath = r.current || null;
  currentTitle = r.title || null;
  markSelected();
  return r;
}
// Show which route is selected, as last read from the server.
function markSelected() {
  document.getElementById('current').textContent =
      currentPath ? 'selected route: ' + (currentTitle || downloadName(currentPath))
                  : 'no route selected yet';
  document.querySelectorAll('.cand').forEach(row => {
    row.classList.toggle('selected',
        norm(row.dataset.gpx) === norm(currentPath));
  });
  restyleLines();
}
refreshCurrent().then(data => {
  if (data.candidates && data.candidates.length) showResult(data);
}).catch(reportError);

// A rejected API key or a stopped BRouter fails every request: say so on load,
// not after the rider has typed one and waited (live 10-14). Plain fetch, not
// apiFetch: health is public and answers 503 with a body when unhealthy.
const PARSER_PROBLEMS = {
  no_key: 'this server has no Claude API key set',
  key_rejected: "this server's Claude API key was rejected and needs replacing",
  rate_limited: 'the Claude API is rate-limiting this server; try again in a minute',
  unreachable: "the Claude API can't be reached right now",
};
async function checkHealth() {
  const health = await fetch('/api/health').then(r => r.json()).catch(() => ({}));
  const problems = [];
  if (health.brouter === 'down') problems.push('The routing engine (BRouter) is down, so new routes and interval spots will fail.');
  if (PARSER_PROBLEMS[health.parser]) problems.push(`Plain-English requests won't work: ${PARSER_PROBLEMS[health.parser]}.`);
  if (problems.length && !document.getElementById('banner').textContent) banner(problems.join(' '), 'partial');
}
checkHealth();

// ---- starting point (persisted per browser) ----
const startInput = document.getElementById('start');
// Enter and the Set button each also fire 'change' (the box commits or loses
// focus): the place already being looked up is not looked up again.
let startInFlight = null;
// A start the rider sets says which place it matched ("Springfield" has
// a dozen); one looked up on load stays quiet.
async function applyStart(place, {announce = true} = {}) {
  if (place === startInFlight) return false;
  startInFlight = place;
  try {
    const r = await apiFetch('/api/geocode?q=' + encodeURIComponent(place));
    const g = await r.json();
    localStorage.setItem('rg_start', place);
    localStorage.setItem('rg_start_at', JSON.stringify([g.lat, g.lon]));
    startInput.value = place;
    startInput.classList.remove('unset');
    map.setView([g.lat, g.lon], 11);
    if (announce && g.name) banner('Start: ' + g.name, true);
    return true;
  } finally { startInFlight = null; }
}
document.getElementById('setstart').onclick = () => applyStart(startInput.value.trim()).catch(reportError);
startInput.addEventListener('keydown', e => {
  if (e.key === 'Enter') applyStart(startInput.value.trim()).catch(reportError);
});
startInput.addEventListener('change', () => {
  const v = startInput.value.trim();
  if (v && v !== localStorage.getItem('rg_start')) applyStart(v).catch(reportError);
});
// The saved start keeps its coordinates: looking it up again on every page
// load spent a slot of the hourly lookup limit and, whenever Nominatim was
// down or the limit reached, greeted the rider with an error banner.
function savedStartAt() {
  try {
    const at = JSON.parse(localStorage.getItem('rg_start_at'));
    return Array.isArray(at) && at.length === 2 && at.every(Number.isFinite) ? at : null;
  } catch { return null; }
}
const savedStart = localStorage.getItem('rg_start');
const savedAt = savedStart && savedStartAt();
if (savedAt) {
  startInput.value = savedStart;
  startInput.classList.remove('unset');
  map.setView(savedAt, 11);
} else if (savedStart) { applyStart(savedStart, {announce: false}).catch(reportError); }
else { startInput.classList.add('unset'); startInput.focus(); }

function showResult(result) {
  if (!result.candidates || !result.candidates.length) {
    // nothing came back — keep whatever is on screen, the log says why
    return;
  }
  candLayers.forEach(c => { map.removeLayer(c.casing); map.removeLayer(c.line); });
  candLayers = [];
  const box = document.getElementById('results');
  box.innerHTML = '';
  let bounds = null;
  result.candidates.forEach((c, i) => {
    const color = COLORS[i % COLORS.length];
    // dark casing under each line; restyleLines() dims non-selected ones
    const casing = L.polyline(c.latlngs, {color:'#10151b', weight: 8,
                                          opacity: 0.55});
    const line = L.polyline(c.latlngs, {color, weight: 5, opacity: 0.85});
    casing.addTo(map); line.addTo(map);
    candLayers.push({gpx: c.gpx, casing, line});
    bounds = bounds ? bounds.extend(line.getBounds()) : line.getBounds();
    const row = document.createElement('div');
    row.className = 'cand';
    row.dataset.gpx = c.gpx;
    // labels carry user-typed text (place names) — build with textContent
    const dot = document.createElement('span');
    dot.className = 'dot'; dot.style.background = color;
    // a button so the keyboard can show it on the map too; its click
    // reaches the row's handler below
    const label = document.createElement('button');
    label.type = 'button'; label.title = 'show on the map';
    label.className = 'label'; label.textContent = c.label + ' ';
    const sel = document.createElement('span');
    sel.className = 'sel'; sel.textContent = '✓ selected';
    label.appendChild(sel);
    // a button, not a link: the address holds the session id, which a
    // hover or "Copy link address" would show, and it can't download
    // without the session header anyway
    const dl = document.createElement('button');
    dl.type = 'button';
    dl.title = 'download for your Garmin'; dl.textContent = 'gpx';
    dl.onclick = async event => {
      event.preventDefault(); event.stopPropagation();
      try {
        const response = await apiFetch('/api/gpx?path=' + encodeURIComponent(c.gpx));
        const url = URL.createObjectURL(await response.blob());
        const download = document.createElement('a');
        download.href = url; download.download = downloadName(c.gpx);
        download.click(); setTimeout(() => URL.revokeObjectURL(url), POLL_INTERVAL_MS);
      } catch (error) { reportError(error); }
    };
    const btn = document.createElement('button');
    btn.className = 'selbtn'; btn.title = 'ride/edit this one instead';
    btn.textContent = 'select';
    row.append(dot, label, dl, btn);
    row.onclick = () => {
      map.fitBounds(line.getBounds(), {padding:[30,30]});
      // peek at a non-selected candidate without changing the selection
      line.setStyle({opacity: 0.95, weight: 6});
      casing.setStyle({opacity: 0.55});
      casing.bringToFront(); line.bringToFront();
      setTimeout(restyleLines, 2500);
    };
    btn.onclick = async (ev) => {
      ev.stopPropagation();
      if (sending) return;
      try {
        await apiFetch('/api/current', {method:'POST', body: JSON.stringify({text: c.gpx})});
        await refreshCurrent();
      } catch (error) { reportError(error); }
    };
    box.appendChild(row);
  });
  if (bounds) map.fitBounds(bounds, {padding:[30,30]});
  // Whoever drew these reads the selection the result made, once; until
  // then, mark the one already known.
  markSelected();
}

async function send() {
  const text = document.getElementById('ask').value.trim();
  if (!text || sending) return;
  setBusy(true); banner('', true); document.getElementById('log').textContent = '...\n';
  const start = localStorage.getItem('rg_start');
  const intent = document.getElementById('intent').value;
  let job;
  try {
    const response = await apiFetch('/api/ask', {method:'POST', body: JSON.stringify({text, start, intent})});
    ({job} = await response.json());
  } catch (error) { reportError(error); setBusy(false); return; }
  await follow(job);
}

// Wait for a job and show its log, outcome and result. Holds the controls
// (and shows Cancel) until the job ends or the wait is given up.
async function follow(job) {
  const cancelBtn = document.getElementById('cancelbtn');
  const log = document.getElementById('log');
  setBusy(true); cancelBtn.hidden = false;
  try {
    const deadline = Date.now() + JOB_WAIT_LIMIT_MS;
    let misses = 0;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, POLL_INTERVAL_MS));
      let j;
      try {
        j = await (await apiFetch('/api/job/' + job)).json();
      } catch (error) {
        // fetch rejects with a TypeError only when no answer came back; the
        // job is still running on the server, so keep waiting for it. Any
        // answer (a 404 for a job the server lost) still ends the wait.
        if (error.name !== 'TypeError') throw error;
        if (++misses > POLL_MISS_LIMIT) {
          throw new Error('Lost contact with the server. The request may still be running; refresh to see its result.');
        }
        banner('Lost contact with the server - still trying...', 'partial');
        continue;
      }
      if (misses) { misses = 0; banner('', true); }
      log.textContent = j.log || '...'; log.scrollTop = log.scrollHeight;
      if (j.status === 'done') {
        banner(j.result.summary || 'Done.', j.result.ok);
        showResult(j.result); await refreshCurrent(); return;
      }
      if (j.status === 'error') throw new Error('Something went wrong - details in the log.');
      if (j.status === 'cancelled') {
        banner('Cancelled - the previous selection is unchanged.', 'partial');
        await refreshCurrent(); return;
      }
      if (j.status !== 'running') throw new Error('Unrecognized job state. Refresh to recover the selected route.');
    }
    throw new Error('Stopped waiting for this job. It may still be running; refresh before submitting another request.');
  } catch (error) { reportError(error); }
  finally { setBusy(false); cancelBtn.hidden = true; }
}
document.getElementById('go').onclick = send;

// A reload mid-request (or after "refresh to see its result") picks the
// running job back up; before, the page forgot it and refused new requests
// as "already running" until it ended unseen.
async function resumeRunning() {
  const {job} = await (await apiFetch('/api/running')).json();
  if (!job || sending) return;
  banner('Still working on your last request...', 'partial');
  document.getElementById('log').textContent = '...\n';
  await follow(job);
}
resumeRunning().catch(() => {});   // an older server without the endpoint: nothing to resume
document.getElementById('cancelbtn').onclick = async () => {
  const button = document.getElementById('cancelbtn');
  button.disabled = true;
  try {
    await apiFetch('/api/cancel', {method:'POST'});
    banner('Cancellation requested. Waiting for the current routing call to finish.', 'partial');
  } catch (error) { reportError(error); }
  finally { button.disabled = false; }
};

// Undo has no redo: one press is one step back. event.detail counts clicks,
// so the second click of a double-click (2) is ignored; keyboard presses are 0.
document.getElementById('undobtn').onclick = async event => {
  if (sending || event.detail > 1) return;
  setBusy(true);
  try {
    const response = await apiFetch('/api/undo', {method:'POST'});
    const result = await response.json();
    banner(result.summary, result.ok); showResult(result); await refreshCurrent();
  } catch (error) { reportError(error); }
  finally { setBusy(false); }
};

// ---- upload an existing route ----
const gpxInput = document.getElementById('gpxfile');
document.getElementById('uploadbtn').onclick = () => gpxInput.click();
gpxInput.onchange = async () => {
  const file = gpxInput.files[0];
  if (!file || sending) return;
  if (file.size > UPLOAD_MAX_MB * 1024 * 1024) {
    banner(`File too large (${UPLOAD_MAX_MB} MB max).`, false);
    gpxInput.value = '';
    return;
  }
  setBusy(true);
  try {
    const body = new FormData(); body.append('file', file);
    const response = await apiFetch('/api/upload', {method:'POST', body});
    const result = await response.json();
    banner(result.summary, result.ok); showResult(result);
    document.getElementById('log').textContent = 'Uploaded ' + file.name + '.';
    await refreshCurrent();
  } catch (error) { reportError(error); }
  finally { setBusy(false); gpxInput.value = ''; }
};
document.getElementById('ask').addEventListener('keydown', e => {
  if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) send();
});
