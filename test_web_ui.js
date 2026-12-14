'use strict';
// Run: node test_web_ui.js. Exercise the actual browser functions with a tiny DOM, no framework.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Control {
  constructor(value = '') { this.value = value; this.checked = false; this.disabled = false; }
  replaceChildren(...options) { this.value = options[0]?.value || ''; }
  setCustomValidity() {}
}
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, new Control());
  return nodes.get(id);
};
let release;
const fields = [{name: '@timestamp', type: 'date'}, {name: 'event.created', type: 'date_nanos'}];
const source = fs.readFileSync(require('node:path').join(__dirname, 'web/app.js'), 'utf8');
const context = vm.createContext({$, console, Date, URLSearchParams, clearTimeout, number: String,
  Option: function (text, value) { return {text, value}; },
  text: (id, value) => { $(id).textContent = value; }, showFields() {}, syncTime() {}, invalidate() {},
  selectedIndex: () => $('index').value === ':custom' ? $('customIndex').value : $('index').value,
  api: path => path === '/api/indices' ? new Promise(resolve => { release = resolve; }) : Promise.resolve(fields),
});
vm.runInContext("let fieldRequest=0,indexRequest=0,catalog=[],fieldTimer,fieldsLoading=false; const defaultTimestamp='@timestamp',defaultTimeSeries=true;", context);
vm.runInContext(source.slice(source.indexOf('async function loadFields('), source.indexOf('function syncShape(')), context);

(async () => {
  $('index').value = 'logs-*'; $('timestamp').value = 'event.created'; $('TimeSeries').checked = false;
  const pending = context.loadIndices();
  assert.equal($('index').disabled, true);
  assert.equal($('customIndex').disabled, true);
  release(['logs-*', 'logs-1']); await pending; await new Promise(setImmediate);
  assert.equal($('index').value, 'logs-*');
  assert.equal($('timestamp').value, 'event.created');
  assert.equal($('TimeSeries').checked, false);
  assert.equal($('index').disabled, false);
  await context.loadFields();
  assert.equal($('timestamp').value, 'event.created');
  assert.equal($('TimeSeries').checked, false);
  const originalApi = context.api, replies = [];
  context.api = () => new Promise(resolve => replies.push(resolve));
  const first = context.loadFields(), second = context.loadFields();
  replies[1](fields); await second;
  replies[0]([{name: 'obsolete', type: 'date'}]); await first;
  assert.equal($('timestamp').value, 'event.created');
  assert.equal($('TimeSeries').checked, false);
  context.api = originalApi;
  await context.loadFields(false);
  assert.equal($('timestamp').value, '@timestamp');
  assert.equal($('TimeSeries').checked, true);
  $('timePreset').value = 'yesterday'; $('local_utc_offset').value = '7';
  const range = Array.from(context.timeRange());
  assert.equal(Date.parse(range[1] + 'Z') - Date.parse(range[0] + 'Z'), 86400000);
  assert.ok(range[1].endsWith('T00:00:00.000'));
  // The submit handler must show errors even when HTML native validation would suppress submit.
  vm.runInContext("let revision=0,previewToken='',exportBusy=false,recoveryBlocked=false,starting=false;", context);
  context.el = (tag, textContent) => ({tag, textContent});
  vm.runInContext(source.slice(source.indexOf('let outputReady'), source.indexOf('function pathRow')), context);
  context.pathRow = String;
  const root = {output_root:'/exports', output_ready:true, output_free_bytes:2048, output_warning:'Low space'};
  context.applyRoot(root); assert.match($('rootStatus').textContent, /2.0 KiB.*Low space/);
  $('outputRoot').value = '/draft'; vm.runInContext('exportBusy=true', context);
  context.api = () => assert.fail('paused export must block root save'); await $('saveRoot').onclick();
  vm.runInContext('exportBusy=false', context);
  context.api = async (url, body) => { assert.equal(url, '/api/output-root'); assert.equal(body.root,'/draft'); return root; };
  await $('saveRoot').onclick(); assert.equal($('outputRoot').value,'/exports');
  context.query = () => ({index: 'logs-*'});
  context.selectTab = context.refreshJobs = () => {};
  vm.runInContext(source.slice(source.indexOf('function invalidate('), source.indexOf('function selectTab(')), context);
  vm.runInContext(source.slice(source.indexOf("$('export').onsubmit"), source.indexOf("$('source').onchange")), context);
  let calls = 0;
  const count = () => $('export').onsubmit({preventDefault() {}});
  context.api = async () => { calls++; throw Error('Cluster rejected count.'); };
  vm.runInContext('fieldsLoading=true', context);
  await count();
  assert.equal(calls, 0);
  assert.match($('queryStatus').textContent, /still loading/);
  vm.runInContext('fieldsLoading=false', context);
  const disclosure = {tagName: 'DETAILS', parentElement: null, open: false};
  const invalid = {id: 'page_size', parentElement: disclosure, labels: [], validationMessage: 'Must be at least 100.', focus() {}, reportValidity() {}};
  $('export').querySelector = () => invalid;
  await count();
  assert.equal(calls, 0);
  assert.equal(disclosure.open, true);
  assert.match($('queryStatus').textContent, /page_size: Must be at least 100/);
  $('export').querySelector = () => null;
  await count();
  assert.equal($('run').disabled, true);
  assert.equal($('preview').disabled, false);
  assert.match($('queryStatus').textContent, /Cluster rejected count/);
  const answer = {token: 'confirmed', total: 0, counts: {'logs-*': 0}, query: {match_all: {}}};
  let resolveCount;
  context.api = () => new Promise(resolve => { resolveCount = resolve; });
  const stale = count(); context.invalidate(); resolveCount(answer); await stale;
  assert.equal($('run').disabled, true);
  assert.equal($('review').hidden, true);
  context.api = async () => answer;
  context.applyRoot({...root, output_ready:false}); await count(); assert.equal($('run').disabled,true);
  context.api = () => assert.fail('unready folder must block start'); await $('run').onclick();
  context.applyRoot(root); context.api = async () => answer;
  await count();
  assert.equal($('count').textContent, '0 matching documents');
  assert.equal($('run').disabled, false);
  context.api = async (path, body) => {
    assert.equal(path, '/api/start'); assert.equal(body.token, 'confirmed'); return {id: 'job'};
  };
  await $('run').onclick();
  assert.equal($('run').disabled, true);
  assert.match($('queryStatus').textContent, /Export started/);
  answer.recovery = {'logs-*': {state:'resume', saved:42}};
  context.api = async () => answer; await count();
  assert.equal($('run').textContent, 'Continue export');
  assert.match($('recovery').textContent, /42 documents saved/);
  answer.recovery['logs-*'] = {state:'complete', saved:42}; await count();
  assert.match($('recovery').textContent, /already complete.*skipped/);
  answer.recovery['logs-*'] = {state:'blocked', saved:42, message:'Fingerprint changed'}; await count();
  assert.equal($('run').disabled, true);
  context.api = () => assert.fail('blocked recovery must not start'); await $('run').onclick();
  delete answer.recovery; context.api = async () => answer; await count();
  let starts = 0, refreshes = 0, tab;
  context.refreshJobs = async () => { refreshes++; };
  context.selectTab = name => { tab = name; };
  context.api = async path => { assert.equal(path, '/api/start'); starts++; throw Error('Failed to fetch'); };
  await $('run').onclick(); await $('run').onclick();
  assert.equal(starts, 1); assert.equal(refreshes, 1); assert.equal(tab, 'jobs');
  assert.match($('queryStatus').textContent, /not confirmed.*Results/);
  class Element {
    constructor(tag, textContent = '') { this.tag = tag; this.textContent = textContent; this.children = []; this.dataset = {}; }
    append(...children) { for (const child of children) { child.remove(); child.parent = this; this.children.push(child); } }
    remove() { if (this.parent) { this.parent.children.splice(this.parent.children.indexOf(this), 1); this.parent = null; } }
    insertBefore(child, next) { child.remove(); child.parent = this; this.children.splice(next ? this.children.indexOf(next) : this.children.length, 0, child); }
    replaceWith(child) { const parent = this.parent, next = parent.children[parent.children.indexOf(this) + 1]; this.remove(); parent.insertBefore(child, next); }
    contains(child) { return this === child || this.children.some(c => c.contains(child)); }
    querySelectorAll(tag) { return this.children.flatMap(c => [...(c.tag === tag ? [c] : []), ...c.querySelectorAll(tag)]); }
    setAttribute(name, value) { this[name] = value; }
  }
  nodes.set('jobList', new Element('div')); nodes.set('showEarlier', new Element('button'));
  context.document = {activeElement: null}; context.el = (tag, text) => new Element(tag, text);
  context.pathRow = path => new Element('path', path);
  context.ExporterTransfer = {canSaveArtifact: () => false};
  vm.runInContext(source.slice(source.indexOf('const artifactControls'), source.indexOf('function syncSource()')), context);
  const jobs = Array.from({length:40}, (_, i) => ({id:String(i), label:`Job ${i}`, state:'complete', rows:[], paths:[], files:[]}));
  context.renderJobs(jobs);
  const cards = [...$('jobList').children];
  assert.equal(cards.filter(c => !c.hidden).length, 10);
  cards[1].append(new Element('a')); context.document.activeElement = cards[1].children.at(-1);
  cards[0].append(new Element('details')); cards[0].children.at(-1).open = true;
  jobs[0] = {...jobs[0], label:'Updated', files:[{id:'open',name:'open.ndjson',label:'Data',size:1}]}; context.renderJobs(jobs);
  assert.equal($('jobList').children[0].querySelectorAll('details')[0].open, true);
  assert.notEqual($('jobList').children[0], cards[0]);
  assert.equal($('jobList').children.slice(1).filter((c, i) => c === cards[i+1]).length, 39);
  assert.equal(context.document.activeElement, cards[1].children.at(-1));
  $('showEarlier').onclick(); assert.equal($('jobList').children.filter(c => !c.hidden).length, 40);
  jobs[39].state = 'paused'; $('showEarlier').onclick(); assert.equal($('jobList').children[39].hidden, false);
  context.syncSource = () => {};
  vm.runInContext("let jobSnapshot='',pollTimer;", context);
  context.setTimeout = () => 1;
  context.api = async () => { throw Error('Transient poll'); };
  await context.refreshJobs(); assert.equal($('jobList').children.length, 40);
  assert.match($('jobStatus').textContent, /Reconnecting/);
  context.api = async () => jobs; await context.refreshJobs();
  assert.equal($('jobList').children[1], cards[1]);
  const failed = context.jobCard({id:'failed',label:'Split',state:'failed',can_resume:true,pause_supported:true,rows:[{index:'bad',exported:2,matched:3,state:'failed',error:'<unsafe>'}],paths:['/exports/logs'],files:[{id:'data',name:'logs.ndjson',label:'Data',path:'/exports/logs/logs.ndjson',size:10},{id:'sum',name:'logs.sha256',label:'Checksum',path:'/exports/logs/logs.sha256',size:10}]});
  assert.equal(failed.dataset.state, 'failed');
  assert.equal(failed.children.filter(c => c.tag === 'path').length, 1);
  assert.equal(failed.children.filter(c => c.tag === 'a').length, 1);
  assert.equal(failed.querySelectorAll('details')[0].querySelectorAll('a').length, 1);
  assert.ok(failed.children.some(c => c.textContent.includes('<unsafe>')));
  assert.ok(failed.children.some(c => c.textContent === 'Resume export'));
  const split = context.jobCard({id:'split', label:'incidents', state:'complete', progress:'Progress: 100% | ETA --:--',
    rows:['one','two'].map(index=>({index,exported:1,matched:1,state:'verified'})),
    files:['one','two'].map(label=>({id:label,name:'incidents.csv',label,size:42,path:`/exports/${label}/incidents.csv`}))});
  const downloads = split.querySelectorAll('a').map(a=>a.textContent);
  assert.match(downloads[0], /one.*incidents\.csv/); assert.match(downloads[1], /two.*incidents\.csv/);
  assert.ok(!split.children.some(c=>c.textContent.includes('ETA')));
  console.log('Web UI regression OK: recovery, lost-start, keyed 40-card updates, focus, batch disclosure, paused discovery, transient poll, compact artifacts and safe row errors.');
})().catch(error => { console.error(error); process.exitCode = 1; });