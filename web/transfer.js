/* Browser-local copy. The exporter retains the source. */
'use strict';
{
const canSaveArtifact = () => globalThis.isSecureContext && typeof globalThis.showDirectoryPicker === 'function';
const activeSaves = new Set();
async function saveArtifact(file, jobId, progress) {
  if (!canSaveArtifact()) throw Error('Folder saving requires a supported browser on HTTPS or localhost.');
  if (activeSaves.has(file.id)) throw Error('This artifact is already being saved.');
  activeSaves.add(file.id);
  try { return await copyArtifact(file, jobId, progress); }
  finally { activeSaves.delete(file.id); }
}
async function copyArtifact(file, jobId, progress) {
  const directory = await showDirectoryPicker({mode: 'readwrite'});
  const clean = s => String(s).replace(/[^A-Za-z0-9._-]/g, '_');
  const name = `export-${clean(jobId)}-${clean(file.id)}-${crypto.randomUUID()}-${clean(file.name).slice(-96)}`;
  try { await directory.getFileHandle(name); throw Error('File already exists. Nothing was overwritten.'); }
  catch (e) { if (e.name !== 'NotFoundError') throw e; }
  const url = '/files/' + encodeURIComponent(file.id);
  const options = {credentials: 'same-origin', cache: 'no-store'};
  const head = await fetch(url, {...options, method: 'HEAD'});
  const size = file.size, tag = head.headers.get('ETag');
  if (head.status !== 200 || !Number.isSafeInteger(size) || size < 0 || head.headers.get('Content-Length') !== String(size) || !/^"[^"\r\n]*"$/.test(tag)) throw Error('Cannot verify source size or version.');
  const handle = await directory.getFileHandle(name, {create: true});
  const writer = await handle.createWritable({keepExistingData: false, mode: 'exclusive'});
  // ponytail: acknowledged offsets live in this tab; durable resume needs a persisted checkpoint.
  const state = {url, options, tag, size, writer, progress, offset: 0, network: false};
  try {
    for (let attempt = 1; attempt <= 3; attempt++) if (await copyRange(state, attempt)) break;
    await writer.close(); return name;
  } catch (e) {
    try { await writer.abort(); } catch (cleanup) { throw Error(`${e.message}; aborting write failed: ${cleanup.message}`, {cause: e}); }
    throw e;
  }
}
async function copyRange(state, attempt) {
  const offset = state.offset;
  const headers = offset ? {Range: `bytes=${offset}-`, 'If-Range': state.tag} : {};
  let response, reader;
  try {
    state.network = true;
    response = await fetch(state.url, {...state.options, headers});
    state.network = false;
    if (response.status !== (offset ? 206 : 200) || response.headers.get('ETag') !== state.tag ||
        response.headers.get('Content-Length') !== String(state.size - offset) ||
        (offset && response.headers.get('Content-Range') !== `bytes ${offset}-${state.size - 1}/${state.size}`)) throw Error('Source changed or invalid download range.');
    if (!response.body && !state.size) return true;
    reader = response.body.getReader();
    for (;;) {
      state.network = true;
      const chunk = await reader.read();
      if (chunk.done) break;
      state.network = false;
      if (chunk.value.byteLength > state.size - state.offset) throw Error('Download exceeded advertised size.');
      await state.writer.write(chunk.value); state.offset += chunk.value.byteLength; state.progress(state.offset);
    }
    if (state.offset !== state.size) { state.network = true; throw Error('Download ended before advertised size.'); }
    return true;
  } catch (e) {
    try { await (reader ?? response?.body)?.cancel(); }
    catch (cleanup) { if (cleanup !== e) throw Error(`${e.message}; cancelling download failed: ${cleanup.message}`, {cause: e}); }
    if (!state.network || attempt === 3 || state.offset === state.size) throw e;
    return false;
  } finally { reader?.releaseLock(); }
}
globalThis.ExporterTransfer = {canSaveArtifact, saveArtifact};
}
