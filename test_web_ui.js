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
vm.runInContext("let fieldRequest=0,indexRequest=0,catalog=[],fieldTimer; const defaultTimestamp='@timestamp',defaultTimeSeries=true;", context);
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
  console.log('Web UI regression OK: discovery locks, timestamp/TimeSeries preservation, yesterday midnight.');
})().catch(error => { console.error(error); process.exitCode = 1; });
