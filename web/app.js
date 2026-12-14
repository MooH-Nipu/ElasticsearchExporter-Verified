'use strict';
const $ = id => document.getElementById(id);
const text = (id, value) => { $(id).textContent = value; };
const el = (tag, value) => Object.assign(document.createElement(tag), {textContent: value});
const number = n => n.toLocaleString();
const numeric = ['page_size', 'page_delay', 'request_timeout', 'local_utc_offset', 'export_utc_offset'];
let token = '', previewToken = '', revision = 0, fieldRequest = 0, indexRequest = 0, catalog = [], jobSnapshot = '', pollTimer, fieldTimer;
let defaultTimestamp = '@timestamp', defaultTimeSeries = true;
let fieldsLoading = false, exportBusy = false, recoveryBlocked = false, starting = false;
const selectedIndex = () => ($('index').value === ':custom' ? $('customIndex').value : $('index').value).trim();

async function api(path, body, upload = false) {
  // credentials: 'same-origin' keeps the LAN key cookie on API calls, not just page loads.
  const options = {cache: 'no-store', credentials: 'same-origin'};
  if (body !== undefined) Object.assign(options, {method: 'POST', headers: {
    'Content-Type': upload ? 'application/octet-stream' : 'application/json', 'X-Export-Token': token
  }, body: upload ? body : JSON.stringify(body)});
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw Object.assign(Error(data.error || `Request failed (${response.status}).`), {status: response.status});
  return data;
}
function setSession(session) {
  const connected = Boolean(session && session.connected);
  const chip = $('sessionChip');
  chip.dataset.state = connected ? 'on' : 'off';
  text('sessionText', connected ? `${session.cluster || session.url}${session.version ? ' · v' + session.version : ''}` : 'Not connected');
  chip.title = connected ? `${session.url}${session.username ? ' as ' + session.username : ', no auth'}` : 'No cluster connected';
  $('disconnect').hidden = !connected;
  $('gate').hidden = connected;
  $('workspace').hidden = !connected;
  if (!connected) {
    indexRequest++; historyRequest++; clearTimeout(pollTimer); clearTimeout(fieldTimer); resetFields(); invalidate();
  }
}
function invalidate() {
  revision++;
  previewToken = ''; recoveryBlocked = false;
  text('run', 'Start export');
  $('run').disabled = true;
  $('review').hidden = true;
  text('queryStatus', '');
}
function selectTab(name) {
  for (const tab of ['query', 'jobs', 'files']) {
    $('tab-' + tab).setAttribute('aria-selected', String(tab === name));
    $(tab).hidden = tab !== name;
  }
}
function addFilter(field = '') {
  invalidate();
  const row = el('div', ''); row.className = 'filterRow';
  const mode = el('select', ''); mode.append(new Option('Include', 'include'), new Option('Exclude', 'exclude'));
  const key = el('input', ''), value = el('input', '');
  key.setAttribute('list', 'fieldChoices'); key.value = field; key.placeholder = 'agent.name'; value.placeholder = 'web-*';
  for (const [caption, control] of [['Rule', mode], ['Field', key], ['Value or pattern', value]]) {
    const label = el('label', caption); label.append(control); row.append(label);
  }
  key.required = value.required = true;
  const remove = el('button', 'Remove'); remove.type = 'button';
  remove.onclick = () => { row.remove(); invalidate(); $('addFilter').focus(); };
  row.append(remove); $('filters').append(row); (field ? value : key).focus();
}
function showFields() {
  const phrase = $('findField').value.trim().toLowerCase();
  const matches = catalog.filter(x => x.name.toLowerCase().includes(phrase));
  const rows = [];
  for (const {name, type} of matches.slice(0, 100)) {
    const li = el('li', '');
    const caption = el('span', `${name} · ${type}`); caption.title = `${name} · ${type}`; li.append(caption);
    const use = el('button', 'Query'); use.type = 'button'; use.setAttribute('aria-label', `Query on ${name}`);
    use.onclick = () => {
      const input = $('expression'); input.value += `${input.value.trim() ? ' AND ' : ''}${name}: ""`;
      input.focus(); input.setSelectionRange(input.value.length - 1, input.value.length - 1); invalidate();
    };
    const pick = el('button', 'Export field'); pick.type = 'button'; pick.setAttribute('aria-label', `Add ${name} to output`);
    pick.onclick = () => {
      const paths = new Set($('paths').value.split(',').map(s => s.trim()).filter(Boolean));
      paths.add(name.replace(/\.keyword$/, '')); $('paths').value = [...paths].join(',');
      $('shape').value = 'selected'; syncShape(); invalidate(); $('paths').focus();
    };
    li.append(use, pick); rows.push(li);
  }
  $('dictionaryList').replaceChildren(...rows);
  text('fieldStatus', `${number(matches.length)} matching field${matches.length === 1 ? '' : 's'}${matches.length > rows.length ? '; showing the first 100. Type to narrow the list.' : '.'}`);
}
async function loadFields(preserve = true) {
  const index = selectedIndex();
  if (!index) return;
  const previous = preserve ? $('timestamp').value || defaultTimestamp : defaultTimestamp;
  invalidate(); resetFields(preserve); const seq = fieldRequest;
  fieldsLoading = true;
  $('dictionary').open = true; text('fieldStatus', 'Loading searchable fields…');
  try {
    const fields = await api('/api/fields?' + new URLSearchParams({index}));
    if (seq !== fieldRequest) return;
    catalog = fields; $('fieldChoices').replaceChildren(...fields.slice(0, 2000).map(x => new Option(x.name, x.name)));
    const dates = fields.filter(x => x.type.split(', ').some(t => ['date', 'date_nanos'].includes(t))).map(x => x.name);
    $('timestamp').replaceChildren(...(dates.length ? dates.map(n => new Option(n, n)) : [new Option('No mapped date fields', '')]));
    if (dates.includes(previous)) $('timestamp').value = previous;
    $('timestamp').disabled = !dates.length;
    if (!dates.length || !preserve) $('TimeSeries').checked = dates.length > 0 && defaultTimeSeries;
    $('resume').disabled = !$('TimeSeries').checked;
    syncTime(); showFields(); invalidate();
  } catch (e) { if (seq === fieldRequest) { text('fieldStatus', e.message); syncTime(); } }
  finally { if (seq === fieldRequest) fieldsLoading = false; }
}
function resetFields(preserve = false) {
  fieldsLoading = false;
  fieldRequest++; catalog = []; $('dictionaryList').replaceChildren(); $('fieldChoices').replaceChildren();
  if (!preserve) $('timestamp').replaceChildren(new Option('Choose an index to load date fields', ''));
  $('timestamp').disabled = true;
  text('fieldStatus', 'Choose an index to load its fields automatically.');
}
function indexChanged(preserve = false) {
  clearTimeout(fieldTimer); invalidate();
  const custom = $('index').value === ':custom';
  $('customIndexLabel').hidden = !custom; $('customIndex').required = custom;
  if (selectedIndex()) loadFields(preserve); else resetFields();
}
async function loadIndices(preferred = selectedIndex()) {
  invalidate(); const seq = ++indexRequest; $('refreshIndices').disabled = $('index').disabled = $('customIndex').disabled = true; text('discovery', 'Looking up indices…');
  try {
    const names = await api('/api/indices'); if (seq !== indexRequest) return;
    $('index').replaceChildren(new Option('Choose an index…', ''), ...names.map(n => new Option(n, n)), new Option('Custom index or wildcard…', ':custom'));
    if (preferred) {
      $('index').value = names.includes(preferred) ? preferred : ':custom';
      if (!names.includes(preferred)) $('customIndex').value = preferred;
    }
    text('discovery', names.length ? `${number(names.length)} index groups / standalone indices. Rolling indices are grouped automatically; use Custom for one exact index.` : 'No indices listed. Try a custom index if your account has read access.');
    indexChanged(true);
  } catch (err) {
    if (seq !== indexRequest) return;
    $('index').replaceChildren(new Option('Choose an index…', ''), new Option('Custom index or wildcard…', ':custom'));
    if (preferred) { $('index').value = ':custom'; $('customIndex').value = preferred; }
    indexChanged(true); text('discovery', `${err.message} You can still enter a custom index or retry discovery.`);
  } finally { if (seq === indexRequest) $('refreshIndices').disabled = $('index').disabled = $('customIndex').disabled = false; }
}
function syncTime() {
  const custom = $('timePreset').value === 'custom';
  $('timeBounds').hidden = !custom;
  $('start').required = $('end').required = custom;
  $('timestamp').required = $('timePreset').value !== 'all';
  $('end').setCustomValidity('');
}
function timeRange() {
  const preset = $('timePreset').value;
  if (preset === 'all') return ['', ''];
  if (preset === 'custom') {
    const start = $('start').value, end = $('end').value;
    if (!start || !end || Date.parse(start + 'Z') > Date.parse(end + 'Z')) throw Error('Choose both dates; start must not be later than end.');
    return [start, end];
  }
  // Wall-clock values in configured input offset, not the computer/browser timezone.
  let end = Date.now() + Number($('local_utc_offset').value) * 3600000, start;
  const midnight = Date.parse(new Date(end).toISOString().slice(0, 10) + 'T00:00:00.000Z');
  if (preset === 'today') start = midnight;
  else if (preset === 'yesterday') { start = midnight - 86400000; end = midnight; }
  else start = end - {'15m': 900000, '1h': 3600000, '24h': 86400000, '7d': 604800000}[preset];
  return [start, end].map(t => new Date(t).toISOString().slice(0, -1));
}
function syncShape() {
  const hidden = $('shape').value !== 'selected'; $('pathsLabel').hidden = hidden; $('paths').required = !hidden;
}
function syncZone() {
  const val = $('local_utc_offset').value;
  text('zone', `Dates use UTC${Number(val) >= 0 ? '+' : ''}${val}, not your browser timezone. Relative ranges end when you count matches; review fixes that window for export.`);
}
function query() {
  const advanced = {TimeSeries: $('TimeSeries').checked, resume: $('resume').checked};
  for (const id of numeric) if ($(id).value !== '') advanced[id] = $(id).valueAsNumber;
  for (const id of ['timestamp', 'pit_keepalive']) if ($(id).value.trim()) advanced[id] = $(id).value.trim();
  const include = [], exclude = [];
  for (const row of $('filters').children) {
    const [field, value] = row.querySelectorAll('input');
    (row.querySelector('select').value === 'include' ? include : exclude).push(`${field.value.trim()}=${value.value.trim()}`);
  }
  const [start, end] = timeRange();
  if (start && !$('timestamp').value) throw Error('Choose an index with a mapped date field, or select All dates.');
  return {index: selectedIndex(), query: $('expression').value.trim(), include, exclude, logic: $('logic').value, start, end, end_exclusive: $('timePreset').value === 'yesterday',
    fields: {all: 'all', selected: $('paths').value, hit: null}[$('shape').value], format: $('format').value,
    name: $('name').value.trim(), folder: $('folder').value.trim(), split: $('split').checked,
    exact_source: $('exactSource').checked, advanced};
}
let outputReady = false, savingRoot = false;
const bytes = n => {
  if (!Number.isSafeInteger(n) || n < 0) return 'unknown';
  for (const [unit, scale] of [['TiB', 2**40], ['GiB', 2**30], ['MiB', 2**20], ['KiB', 1024]])
    if (n >= scale) return `${(n / scale).toFixed(1)} ${unit}`;
  return `${n} B`;
};
function applyRoot(cfg) {
  outputReady = cfg.output_ready === true; $('outputRoot').value = cfg.output_root;
  text('rootStatus', `${cfg.output_root} · Free space: ${bytes(cfg.output_free_bytes)}. ${cfg.output_warning || ''}`);
}
$('saveRoot').onclick = async () => {
  if (savingRoot || exportBusy) return;
  invalidate(); savingRoot = $('saveRoot').disabled = true;
  try { applyRoot(await api('/api/output-root', {root: $('outputRoot').value})); }
  catch (e) { outputReady = false; text('rootStatus', e.message); }
  finally { invalidate(); savingRoot = false; $('saveRoot').disabled = exportBusy; }
};
function pathRow(path) {
  const row = el('div', ''), label = el('code', path), copy = el('button', 'Copy path'), status = el('span', '');
  row.className = 'artifactPath'; copy.type = 'button'; copy.setAttribute('aria-label', `Copy path: ${path}`); status.setAttribute('role', 'status');
  copy.onclick = async () => {
    try { await navigator.clipboard.writeText(path); status.textContent = 'Copied.'; }
    catch { const range = document.createRange(); range.selectNodeContents(label); const selection = window.getSelection();
      selection.removeAllRanges(); selection.addRange(range); status.textContent = 'Clipboard unavailable. Copy the selected path manually.'; }
  };
  row.append(label, copy, status); return row;
}
const artifactControls = new Map();
function artifactControl(job, f) {
  if (artifactControls.has(f.id)) return artifactControls.get(f.id);
  const row = el('div', ''), button = el('button', 'Save to this device'), status = el('span', '');
  button.type = 'button'; button.disabled = !globalThis.ExporterTransfer.canSaveArtifact(); button.setAttribute('aria-label', `Save to this device: ${f.name}`);
  status.setAttribute('role', 'status'); if (button.disabled) status.textContent = 'Folder saving requires a supported browser on HTTPS or localhost. Use the download link instead.';
  button.onclick = async () => {
    if (button.disabled) return;
    button.disabled = true; status.textContent = 'Choose a folder…';
    try { const name = await globalThis.ExporterTransfer.saveArtifact(f, job.id, n => { status.textContent = `${bytes(n)} of ${bytes(f.size)}`; }); status.textContent = `Saved: ${name}`; }
    catch (e) { status.textContent = `Not saved: ${e.message}. Source remains on exporter.`; }
    finally { button.disabled = false; }
  };
  row.className = 'deviceCopy'; row.append(button, status); artifactControls.set(f.id, row); return row;
}
function jobCard(job) {
  const card = el('article', ''); card.className = 'entry'; card.dataset.state = job.state;
  card.dataset.jobId = job.id;
  const status = {running:'Exporting', pausing:'Pausing', paused:'Paused', complete:'Verified', mismatch:'Count mismatch', failed:'Stopped — failed'}[job.state] || job.state;
  card.append(el('h3', `${job.label} · ${status}`));
  if (job.progress && job.state !== 'complete') card.append(Object.assign(el('p', job.progress.replace(/^Progress: \[[#-]+\] /, 'Progress: ')), {className: 'progress'}));
  const interrupted = job.state === 'failed' && job.can_resume === true;
  const resumable = job.state === 'paused' || interrupted;
  if (['running', 'pausing', 'paused'].includes(job.state) || interrupted) {
    const button = el('button', resumable ? 'Resume export' : job.state === 'pausing' ? 'Pausing…' : 'Pause export');
    button.type = 'button'; button.dataset.job = job.id; button.disabled = job.state === 'pausing' || (!interrupted && !job.pause_supported);
    button.onclick = async () => {
      button.disabled = true;
      try { await api('/api/control', {id: job.id, action: resumable ? 'resume' : 'pause'}); await refreshJobs(); }
      catch (err) { await refreshJobs(); text('jobStatus', err.message); button.disabled = false; }
    };
    card.append(button);
    if (!job.pause_supported && !interrupted) card.append(el('p', 'Pause requires time-series mode and checkpoint resume.'));
  }
  if (job.error) card.append(el('p', job.error));
  for (const r of job.rows) {
    card.append(el('div', `${r.index} — ${number(r.exported)} / ${number(r.matched)} · ${r.state}${r.error ? ` · ${r.error}` : ''}`));
    if (r.state === 'failed' && !r.can_resume && !job.can_resume && !r.exported) card.append(el('p', 'Nothing was written for this target. Count and start again.'));
  }
  const directories = new Set(job.paths || []);
  for (const f of job.files) if (f.path) directories.add(f.path.replace(/[\\/][^\\/]+$/, ''));
  for (const path of directories) card.append(pathRow(path));
  const files = el('details', ''); files.className = 'fileDetails'; files.append(el('summary', 'Files · paths, checksums and device saving'));
  for (const f of job.files) {
    const label = f.label && f.label !== f.name ? `${f.label} · ` : '';
    const a = el('a', `Download ${label}${f.name} (${bytes(f.size)})`); a.href = '/files/' + encodeURIComponent(f.id); a.download = f.name;
    const data = /\.(csv|ndjson|jsonl|json)$/i.test(f.name);
    (data ? card : files).append(a);
    const detail = el('div', `${f.label}: ${f.path || f.name}`); detail.className = 'filePath'; files.append(detail, artifactControl(job, f));
  }
  if (job.files.length) card.append(files);
  return card;
}
let historyRequest = 0, showEarlier = false;
const jobCards = new Map();
function renderJobs(jobs) {
  const ids = new Set(jobs.map(j => j.id));
  for (const [id, entry] of jobCards) if (!ids.has(id)) { entry.card.remove(); jobCards.delete(id); }
  jobs.forEach((job, index) => {
    const signature = JSON.stringify(job), previous = jobCards.get(job.id);
    let card = previous?.card;
    // ponytail: defer a focused card's patch until focus leaves; never interrupt a download or device copy.
    if (!previous || (signature !== previous.signature && !card.contains(document.activeElement))) {
      const replacement = jobCard(job);
      if (card) {
        replacement.querySelectorAll('details').forEach((d, i) => { d.open = card.querySelectorAll('details')[i]?.open || false; });
        card.replaceWith(replacement);
      } else $('jobList').append(replacement);
      card = replacement; jobCards.set(job.id, {card, signature});
    }
    if (previous && signature !== previous.signature && card.contains(document.activeElement)) {
      card.onfocusout = () => queueMicrotask(() => renderJobs(jobs));
    }
    if ($('jobList').children[index] !== card) $('jobList').insertBefore(card, $('jobList').children[index] || null);
    card.hidden = !showEarlier && index >= 10 && !['running', 'pausing', 'paused'].includes(job.state) && !card.contains(document.activeElement);
  });
  $('showEarlier').hidden = jobs.length <= 10;
  $('showEarlier').textContent = showEarlier ? 'Show recent results' : `Show earlier results (${jobs.length - 10})`;
  $('showEarlier').setAttribute('aria-expanded', String(showEarlier));
  $('showEarlier').onclick = () => { showEarlier = !showEarlier; renderJobs(jobs); };
}
async function refreshJobs() {
  const seq = ++historyRequest; clearTimeout(pollTimer);
  try {
    const jobs = await api('/api/jobs'); if (seq !== historyRequest) return;
    const snapshot = JSON.stringify(jobs);
    renderJobs(jobs);
    if (snapshot !== jobSnapshot) {
      jobSnapshot = snapshot;
      const before = $('source').value, choices = [new Option('Upload a file', '')];
      for (const j of jobs) for (const f of j.files) if (/\.(csv|ndjson|jsonl|json)$/i.test(f.name)) choices.push(new Option(`${j.label} / ${f.label}: ${f.name}`, f.id));
      $('source').replaceChildren(...choices); if (choices.some(o => o.value === before)) $('source').value = before; syncSource();
    }
    const busy = jobs.some(j => ['running', 'pausing'].includes(j.state));
    exportBusy = jobs.some(j => ['running', 'pausing', 'paused'].includes(j.state));
    $('saveRoot').disabled = exportBusy || savingRoot;
    $('run').disabled = !previewToken || exportBusy || !outputReady || savingRoot || recoveryBlocked || starting;
    $('disconnect').disabled = exportBusy;
    text('jobStatus', busy ? 'Export in progress…' : exportBusy ? 'Export paused. Resume it below before starting another job.' : jobs.length ? '' : 'No jobs yet. Your exports and filtered files will appear here.');
    if (busy) pollTimer = setTimeout(refreshJobs, 650);
  } catch {
    if (seq !== historyRequest) return; text('jobStatus', 'Cannot read job status. Reconnecting…'); pollTimer = setTimeout(refreshJobs, 3500);
  }
}
function syncSource() { const upload = !$('source').value; $('uploadLabel').hidden = !upload; $('upload').required = upload; }
async function enterWorkspace(session) {
  setSession(session);
  const cfg = await api('/api/config'); token = cfg.token; const d = cfg.defaults; applyRoot(cfg);
  for (const k of [...numeric, 'pit_keepalive']) $(k).value = d[k];
  defaultTimestamp = d.timestamp; defaultTimeSeries = d.TimeSeries; $('name').value = d.output_name || ''; $('format').value = d.output_format;
  for (const k of ['resume', 'TimeSeries']) $(k).checked = d[k]; $('resume').disabled = !d.TimeSeries;
  syncZone(); syncShape(); syncSource(); syncTime(); $('preview').disabled = $('postFilter').querySelector('button').disabled = false;
  refreshJobs();
  await loadIndices(d.index_name || '');
}
$('connectForm').onsubmit = async e => {
  e.preventDefault(); $('connect').disabled = true; text('connectStatus', 'Testing the cluster…');
  try {
    const session = await api('/api/connect', {url: $('esUrl').value.trim(), username: $('esUser').value.trim(), password: $('esPass').value});
    $('esPass').value = ''; text('connectStatus', '');
    await enterWorkspace(session);
  } catch (err) { text('connectStatus', err.message); }
  finally { $('connect').disabled = false; }
};
$('disconnect').onclick = async () => {
  $('disconnect').disabled = true;
  try { setSession(await api('/api/disconnect', {})); $('esUrl').value = ''; $('esUser').value = ''; $('esPass').value = ''; }
  catch (err) { text('queryStatus', err.message); }
  finally { $('disconnect').disabled = false; }
};
for (const name of ['query', 'jobs', 'files']) $('tab-' + name).onclick = () => selectTab(name);
$('browse').onclick = () => loadFields();
$('index').onchange = () => indexChanged();
$('refreshIndices').onclick = () => loadIndices(selectedIndex());
$('customIndex').oninput = () => {
  resetFields(); invalidate(); fieldsLoading = Boolean(selectedIndex());
  clearTimeout(fieldTimer); fieldTimer = setTimeout(() => loadFields(false), 400);
};
$('timePreset').onchange = syncTime;
for (const id of ['start', 'end']) $(id).oninput = () => { $('end').setCustomValidity(''); };
$('findField').oninput = showFields;
$('addFilter').onclick = () => addFilter();
$('shape').onchange = syncShape;
$('local_utc_offset').oninput = syncZone;
$('TimeSeries').onchange = () => { $('resume').disabled = !$('TimeSeries').checked; };
$('export').addEventListener('input', e => { if (e.target.id !== 'findField') invalidate(); });
$('export').addEventListener('change', e => { if (e.target.id !== 'findField') invalidate(); });
$('export').onsubmit = async e => {
  e.preventDefault(); invalidate();
  if (fieldsLoading || $('index').disabled) { text('queryStatus', 'Index fields are still loading. Wait, then count matches again.'); return; }
  const invalid = $('export').querySelector('input:invalid, select:invalid, textarea:invalid');
  if (invalid) {
    for (let p = invalid.parentElement; p; p = p.parentElement) if (p.tagName === 'DETAILS') p.open = true;
    text('queryStatus', `${invalid.labels[0]?.firstChild.textContent.trim() || invalid.id}: ${invalid.validationMessage}`);
    invalid.focus(); invalid.reportValidity(); return;
  }
  const seq = revision; $('preview').disabled = true; text('preview', 'Counting…');
  text('queryStatus', 'Counting matches. No files have been written.');
  try {
    const p = await api('/api/preview', query());
    if (seq !== revision) return;
    previewToken = p.token; text('count', `${number(p.total)} matching document${p.total === 1 ? '' : 's'}`);
    $('breakdown').replaceChildren(...Object.entries(p.counts).map(([index, n]) => el('li', `${index}: ${number(n)}`)));
    text('dsl', JSON.stringify(p.query, null, 2)); text('queryStatus', p.warning || 'Count complete. Nothing has been written.');
    text('plannedRoot', `Exporter folder: ${p.output_root} · Free space: ${bytes(p.output_free_bytes)}`);
    $('plannedPaths').replaceChildren(...(p.output_paths || []).map(pathRow));
    const recovery = Object.entries(p.recovery || {});
    recoveryBlocked = recovery.some(([, r]) => r.state === 'blocked');
    text('recovery', recovery.map(([index, r]) => `${index}: ${r.state === 'resume' ? `${number(r.saved)} documents saved; Starting continues this export from its checkpoint.` : r.state === 'complete' ? `${number(r.saved)} documents saved; already complete / will be skipped.` : r.state === 'blocked' ? `Blocked: ${r.message || 'Existing output cannot be safely continued.'}` : 'Starts fresh.'}`).join('\n'));
    text('run', recovery.some(([, r]) => r.state === 'resume') ? 'Continue export' : 'Start export');
    $('review').hidden = false; $('run').disabled = exportBusy || !outputReady || savingRoot || recoveryBlocked;
  } catch (err) { if (seq === revision) text('queryStatus', err.message); }
  finally { $('preview').disabled = false; text('preview', 'Count matches'); }
};
$('run').onclick = async () => {
  if (!previewToken || exportBusy || !outputReady || savingRoot || recoveryBlocked || starting) return;
  const approved = previewToken; starting = true; $('run').disabled = true; text('run', 'Starting…');
  try {
    await api('/api/start', {token: approved}); invalidate(); text('queryStatus', 'Export started. Follow progress in Results.');
  } catch (err) {
    invalidate(); text('queryStatus', err.status === 400 ? `${err.message} Export did not start. Count again.` : `${err.message} Start not confirmed. Check Results before counting again; no automatic retry was sent.`);
  } finally { starting = false; text('run', 'Start export'); selectTab('jobs'); await refreshJobs(); }
};
$('source').onchange = syncSource;
$('postFilter').onsubmit = async e => {
  e.preventDefault(); const button = e.submitter || $('postFilter').querySelector('button'); button.disabled = true;
  try {
    const opts = {field: $('offlineField').value.trim(), values: $('offlineValues').value, name: $('filterName').value.trim()};
    text('filterStatus', 'Filtering file…');
    if ($('source').value) await api('/api/filter', {...opts, source: $('source').value});
    else {
      const file = $('upload').files[0]; if (!file || file.size > 512 * 1024 * 1024) throw Error('Choose a file of 512 MiB or less.');
      await api('/api/filter?' + new URLSearchParams({...opts, file: file.name}), file, true);
    }
    text('filterStatus', 'Filtered file ready in Results.'); await refreshJobs(); selectTab('jobs');
  } catch (err) { text('filterStatus', err.message); } finally { button.disabled = false; }
};
async function init() {
  $('preview').disabled = $('postFilter').querySelector('button').disabled = true;
  try {
    const cfg = await api('/api/config'); token = cfg.token;
    if (cfg.lan) text('connectNote', 'LAN test mode: this page is plain HTTP, so a password would cross your home network unencrypted. Use loopback for real credentials.');
    if (cfg.session && cfg.session.env_url) $('esUrl').value = cfg.session.env_url;
    if (cfg.session && cfg.session.connected) { await enterWorkspace(cfg.session); return; }
    setSession(null);
  } catch { text('connectStatus', 'Cannot load local settings. Restart the exporter and reload this page.'); }
}
init();