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
  vm.runInContext("let revision=0,previewToken='',exportBusy=false;", context);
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
  console.log('Web UI regression OK: discovery overlap, date preservation, visible validation, count/start, stale-count rejection.');
})().catch(error => { console.error(error); process.exitCode = 1; });