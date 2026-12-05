import { Zip, ZipPassThrough } from 'fflate/browser';

const CHUNK = 64 * 1024;
const MAX_MANIFEST_PAGE = 256 * 1024;
const MAX_ITEMS = 2_000;
const MAX_BYTES = 2 ** 31;
const MAX_EDITOR_BYTES = 16 * 1024 * 1024;
const MAX_DRIVE_BYTES = 256 * 1024 * 1024;
const DRIVE_PAGE_SIZE = 50;
const EXPORT_MS = 5 * 60 * 1000;
const encoder = new TextEncoder();
const driveId = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;

function invalid() {
  return new Error('Invalid app export response');
}

function appClient([binding, root, cookie], signal) {
  const origin = new URL(root).origin;
  return {
    origin,
    request(path, { method = 'GET', authenticated = true, requestSignal = signal } = {}) {
      const url = new URL(path, origin);
      if (url.origin !== origin || url.username || url.password || url.hash) throw invalid();
      const headers = { accept: method === 'POST' ? 'text/html' : 'application/json' };
      if (authenticated) headers.cookie = cookie;
      if (method === 'POST') {
        headers.origin = url.origin;
        headers['content-type'] = 'application/x-www-form-urlencoded';
      }
      return binding.fetch(new Request(url, { method, headers, redirect: 'manual', signal: requestSignal }));
    }
  };
}

export function exportSignInRequest(binding, url, method, cookie) {
  const signal = AbortSignal.timeout(10_000);
  return appClient([binding, url, cookie], signal).request(url, { method, authenticated: !!cookie });
}

async function* chunks(body, signal) {
  if (!body) return;
  const reader = body.getReader();
  let complete = false;
  try {
    while (true) {
      signal.throwIfAborted();
      const { value, done } = await reader.read();
      if (done) {
        complete = true;
        return;
      }
      for (let offset = 0; offset < value.length; offset += CHUNK) {
        signal.throwIfAborted();
        yield value.subarray(offset, offset + CHUNK);
      }
    }
  } finally {
    if (!complete) await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

async function json(response, limit, signal) {
  if (response.headers.get('content-type')?.split(';')[0] !== 'application/json') {
    await response.body?.cancel();
    throw invalid();
  }
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let size = 0;
  let content = '';
  for await (const chunk of chunks(response.body, signal)) {
    size += chunk.length;
    if (size > limit) throw invalid();
    content += decoder.decode(chunk, { stream: true });
  }
  return JSON.parse(content + decoder.decode());
}

async function editorExport(app, endpoint, contentType, emptyMessage, signal) {
  const response = await app.request(endpoint);
  if (response.status === 404) {
    const error = await json(response, 4096, signal);
    if (error?.message === emptyMessage) return null;
    throw invalid();
  }
  const type = response.headers.get('content-type')?.split(';')[0];
  if (response.status !== 200 || type !== contentType) {
    await response.body?.cancel();
    throw invalid();
  }
  return response;
}

function downloadPath(value, id, accountId) {
  if (typeof value !== 'string' || value.length > 512 || !value.startsWith('/api/export/download?')) throw invalid();
  const url = new URL(value, 'https://export.invalid');
  const params = url.searchParams;
  if (url.hash || [...params].length !== 4 || params.get('id') !== id || params.get('account') !== accountId ||
      !/^\d{13}$/.test(params.get('expires') ?? '') || !/^[a-f0-9]{64}$/.test(params.get('signature') ?? '')) {
    throw invalid();
  }
  return value;
}

async function drivePage(app, after, signal) {
  const response = await app.request(after ? '/api/export?after=' + after : '/api/export');
  if (response.status !== 200) {
    await response.body?.cancel();
    throw invalid();
  }
  const page = await json(response, MAX_MANIFEST_PAGE, signal);
  if (page?.version !== 1 || page.origin !== app.origin ||
      !Array.isArray(page.entries) || page.entries.length > DRIVE_PAGE_SIZE ||
      (page.next !== null && (page.entries.length !== DRIVE_PAGE_SIZE ||
        page.next !== '/api/export?after=' + page.entries.at(-1)?.id))) {
    throw invalid();
  }
  return page;
}

function driveEntry(entry, after) {
  if (!entry || !driveId.test(entry.id) || entry.id <= after ||
      (entry.parent !== null && !driveId.test(entry.parent)) ||
      typeof entry.name !== 'string' || !entry.name.length || entry.name.length > 512 ||
      !Number.isSafeInteger(entry.size) || entry.size < 0 || !Number.isSafeInteger(entry.modifiedAt) ||
      (entry.trashedAt !== null && !Number.isSafeInteger(entry.trashedAt)) ||
      (entry.kind === 'folder' ? entry.download !== null || entry.size !== 0 : entry.kind !== 'file')) {
    throw invalid();
  }
}

async function* archive(drive, first, editors, accountId, requestId, signal) {
  let total = 0;
  let output;
  const zip = new Zip((error, chunk) => {
    if (error) throw error;
    output.push(chunk);
  });
  const flush = function* () {
    yield* output;
    output = [];
  };
  output = [];
  const entries = [];
  const mtime = new Date();
  const write = async function* (path, body, limit, expected = null) {
    const file = new ZipPassThrough(path);
    file.mtime = mtime;
    zip.add(file);
    let bytes = 0;
    for await (const chunk of chunks(body, signal)) {
      bytes += chunk.length;
      total += chunk.length;
      if (bytes > limit || total > MAX_BYTES || (expected !== null && bytes > expected)) throw invalid();
      file.push(chunk);
      yield* flush();
    }
    if (expected !== null && bytes !== expected) throw invalid();
    file.push(new Uint8Array(), true);
    yield* flush();
    return bytes;
  };
  try {
    for (const [app, path, source] of editors) {
      if (!source) continue;
      const bytes = yield* write(path, source.body, MAX_EDITOR_BYTES);
      entries.push({ app, path, bytes });
    }
    let after = '';
    let page = first;
    while (true) {
      for (const entry of page.entries) {
        if (entries.length >= MAX_ITEMS) throw invalid();
        driveEntry(entry, after);
        after = entry.id;
        const { id, parent, name, kind, size, modifiedAt, trashedAt } = entry;
        const path = kind === 'file' ? 'drive/' + id : null;
        if (path) {
          if (size > MAX_DRIVE_BYTES || size + total > MAX_BYTES) throw invalid();
          const response = await drive.request(downloadPath(entry.download, id, accountId), { authenticated: false });
          if (response.status !== 200 || (!response.body && size !== 0)) {
            await response.body?.cancel();
            throw invalid();
          }
          yield* write(path, response.body, MAX_DRIVE_BYTES, size);
        }
        // Archive paths use stable IDs. The manifest preserves display names,
        // hierarchy and trash state without including signed download URLs.
        entries.push({ app: 'drive', id, parent, name, kind, path, bytes: size, modifiedAt, trashedAt });
      }
      if (!page.next) break;
      if (entries.length >= MAX_ITEMS) throw invalid();
      page = await drivePage(drive, after, signal);
    }
    const manifest = new ZipPassThrough('manifest.json');
    manifest.mtime = mtime;
    zip.add(manifest);
    manifest.push(encoder.encode(JSON.stringify({
      version: 1, requestId, generatedAt: mtime.toISOString(),
      apps: { drive: 'exported', docs: editors[0][2] ? 'exported' : 'empty', sheets: editors[1][2] ? 'exported' : 'empty' }
    }).slice(0, -1) + ',"entries":[\n'));
    yield* flush();
    for (const [index, entry] of entries.entries()) {
      manifest.push(encoder.encode((index ? ',\n' : '') + JSON.stringify(entry)));
      yield* flush();
    }
    manifest.push(encoder.encode('\n]}\n'), true);
    yield* flush();
    zip.end();
    yield* flush();
  } finally {
    zip.terminate();
  }
}

export async function exportArchive(connections, accountId, requestId, ctx) {
  const cancelled = new AbortController();
  const signal = AbortSignal.any([cancelled.signal, AbortSignal.timeout(EXPORT_MS)]);
  const [docs, sheets, drive] = connections.map((connection) => appClient(connection, signal));
  const editors = [];
  const report = () => ctx.exports.default.writeRequestId(requestId, true);
  let cleanup;
  const finish = () => cleanup ??= (async () => {
    cancelled.abort();
    for (const [, , response] of editors) {
      if (response?.body && !response.body.locked) await response.body.cancel().catch(() => {});
    }
    try {
      const response = await drive.request('/?/signOut', {
        method: 'POST', requestSignal: AbortSignal.timeout(5000)
      });
      await response.body?.cancel();
      if (response.status !== 303) await report();
    } catch {
      await report();
    }
  })();
  let first;
  try {
    editors.push(['docs', 'docs/document.md', await editorExport(
      docs, '/export?format=md', 'text/markdown', 'Save a document before exporting.', signal)]);
    editors.push(['sheets', 'sheets/sheet.csv', await editorExport(
      sheets, '/export', 'text/csv', 'Save a sheet before exporting.', signal)]);
    first = await drivePage(drive, '', signal);
  } catch {
    ctx.waitUntil(finish());
    throw invalid();
  }
  const iterator = archive(drive, first, editors, accountId, requestId, signal);
  const body = new ReadableStream({
    async pull(controller) {
      try {
        const { value, done } = await iterator.next();
        if (done) {
          ctx.waitUntil(finish());
          controller.close();
        } else {
          controller.enqueue(value);
        }
      } catch {
        ctx.waitUntil(Promise.allSettled([report(), finish()]));
        controller.error(new Error('Export interrupted. Request ID ' + requestId));
      }
    },
    async cancel() {
      cancelled.abort();
      try {
        await iterator.return();
      } finally {
        await finish();
      }
    }
  }, { highWaterMark: 0 });
  return new Response(body, {
    headers: {
      'content-type': 'application/zip',
      'content-disposition': 'attachment; filename="suite-export-' + requestId + '.zip"'
    }
  });
}
