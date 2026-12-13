// Run: node test_web_transfer.js (no browser, disk allocations or network).
'use strict';
const assert = require('node:assert/strict'), vm = require('node:vm');
const source = require('node:fs').readFileSync(require('node:path').join(__dirname, 'web/transfer.js'), 'utf8');
async function check(mode) {
  const big = mode === 'large', first = big ? 2**32 + 1 : 2, size = mode === 'empty' ? 0 : first + 1;
  let gets = 0, aborted = false, closed = false, finish, picked = false;
  const written = [], offsets = [], requests = [];
  const writer = {async write(chunk) { if (mode === 'disk') throw Error('disk'); written.push(chunk.byteLength); },
    async close() { if (mode === 'close') throw Error('close'); if (mode === 'wait') await new Promise(r => { finish = r; }); closed = true; }, async abort() { aborted = true; }};
  const directory = {async getFileHandle(name, options) {
    if (!options && mode !== 'collision') throw Object.assign(Error(), {name:'NotFoundError'});
    return {createWritable(options) { assert.notEqual(mode,'collision','existing sentinel must remain untouched'); assert.equal(options.mode,'exclusive'); return writer; }};
  }};
  const tag = '"one"';
  const context = vm.createContext({isSecureContext: mode !== 'unsupported', crypto:{randomUUID: () => 'test'},
    showDirectoryPicker() { picked = true; if (mode === 'permission') throw Error('permission'); return directory; },
    async fetch(url, options) {
      assert.equal(options.credentials, 'same-origin');
      const head = options.method === 'HEAD', resumed = !head && Boolean(options.headers.Range);
      if (!head) { gets++; requests.push(options.headers); }
      const headers = {'ETag': resumed && mode === 'stale' ? '"two"' : tag, 'Content-Length':String(resumed ? 1 : size),
        'Content-Range': `bytes ${mode === 'range' ? 0 : first}-${size-1}/${size}`};
      let reads = 0;
      return {status: resumed && mode !== '200' ? 206 : 200, headers:{get:k => headers[k]}, body:!size ? new Response(null).body : {async cancel() {}, getReader: () => ({
        async read() {
          if (mode === 'retry') throw Error('network');
          if (resumed && mode === 'short') return {done:true};
          if (!reads++) return {value:{byteLength: mode === 'oversize' ? size+1 : resumed ? 1 : first}};
          if (!resumed && mode !== 'short') throw Error('network'); return {done:true};
        }, async cancel() {}, releaseLock() {}
      })}};
    }});
  vm.runInContext(source, context);
  const file = {id:'artifact', name:'sample.csv', size};
  const pending = context.ExporterTransfer.saveArtifact(file, 'job', n => offsets.push(n));
  if (mode === 'wait') await assert.rejects(context.ExporterTransfer.saveArtifact(file, 'job', () => {}), /already being saved/);
  assert.equal(picked, mode !== 'unsupported');
  const errors = {unsupported:/supported browser/, permission:/permission/, collision:/already exists/, stale:/invalid download range/, range:/invalid download range/, '200':/invalid download range/, disk:/disk/, close:/close/, retry:/network/, oversize:/exceeded/, short:/before advertised/};
  if (errors[mode]) {
    await assert.rejects(pending, errors[mode]); assert.equal(closed,false);
    if (['unsupported','permission','collision'].includes(mode)) assert.equal(gets,0);
    else { assert.ok(aborted); assert.equal(gets, ['retry','short'].includes(mode) ? 3 : ['stale','range','200','close'].includes(mode) ? 2 : 1); }
    return;
  }
  if (mode === 'wait') { let done = false; pending.then(() => { done = true; }); await new Promise(setImmediate); assert.equal(done,false); finish(); }
  assert.match(await pending,/sample.csv$/); assert.ok(closed);
  if (size) { assert.deepEqual(written,[first,1]); assert.deepEqual(offsets,[first,size]); assert.equal(requests[1].Range,`bytes=${first}-`); assert.equal(requests[1]['If-Range'],tag); }
  else assert.deepEqual(written,[]);
}
(async () => { for (const mode of ['normal','large','empty','wait','retry','stale','range','200','disk','close','permission','collision','unsupported','short','oversize']) await check(mode); console.log('15 browser transfer cases passed.'); })().catch(e => {console.error(e);process.exitCode=1;});
