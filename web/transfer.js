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
  let offset = 0;
  try {
    for (let attempt = 1; attempt <= 3; attempt++) {
      let response, reader, networkFailure = false;
      try {
        const headers = offset ? {Range: `bytes=${offset}-`, 'If-Range': tag} : {};
        try { response = await fetch(url, {...options, headers}); } catch (e) { networkFailure = true; throw e; }
        if (response.status !== (offset ? 206 : 200) || response.headers.get('ETag') !== tag ||
            response.headers.get('Content-Length') !== String(size - offset) ||
            (offset && response.headers.get('Content-Range') !== `bytes ${offset}-${size - 1}/${size}`)) throw Error('Source changed or invalid download range.');
        if (!response.body && !size) break;
        reader = response.body.getReader();
        for (;;) {
          let chunk;
          try { chunk = await reader.read(); } catch (e) { networkFailure = true; throw e; }
          if (chunk.done) break;
          if (chunk.value.byteLength > size - offset) throw Error('Download exceeded advertised size.');
          await writer.write(chunk.value); offset += chunk.value.byteLength; progress(offset);
        }
        if (offset !== size) { networkFailure = true; throw Error('Download ended before advertised size.'); }
        break;
      } catch (e) {
        try { if (reader) await reader.cancel(); else await response?.body?.cancel(); }
        catch (cleanup) { if (cleanup !== e) throw Error(`${e.message}; cancelling download failed: ${cleanup.message}`, {cause: e}); }
        if (!networkFailure || attempt === 3 || offset === size) throw e;
      } finally { reader?.releaseLock(); }
    }
    await writer.close(); return name;
  } catch (e) {
    try { await writer.abort(); } catch (cleanup) { throw Error(`${e.message}; aborting write failed: ${cleanup.message}`, {cause: e}); }
    throw e;
  }
}
globalThis.ExporterTransfer = {canSaveArtifact, saveArtifact};
}
