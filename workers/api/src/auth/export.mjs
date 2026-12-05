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
const empty = new Uint8Array();
const driveId = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const editors = [
  ['docs', 'docs/document.md', '/export?format=md', 'text/markdown', 'Save a document before exporting.'],
  ['sheets', 'sheets/sheet.csv', '/export', 'text/csv', 'Save a sheet before exporting.']
];
const limitMessages = {
  entry_limit: 'The 2,000-entry limit was reached.',
  byte_limit: 'The 2 GiB limit was reached.',
  time_limit: 'The five-minute limit was reached.',
  file_limit: 'An item exceeded the size supported by this download.',
  unavailable: 'The app could not complete its download.'
};

class ExportLimit extends Error {
  constructor(reason) {
    super(limitMessages[reason]);
    this.reason = reason;
  }
}

class ArchiveFile extends ZipPassThrough {
  interrupted = false;

  process(chunk, final) {
    // A sequential reader may see a local record without consulting the
    // directory. Give it a checksum mismatch so it cannot validate this file.
    if (final && this.interrupted) this.crc = (~this.crc) >>> 0;
    super.process(chunk, final);
  }
}

function invalid() {
  return new Error('Invalid app export response');
}

async function untilAborted(signal, operation, discard = () => {}) {
  signal.throwIfAborted();
  let abort;
  try {
    return await Promise.race([
      new Promise((_, reject) => {
        abort = () => reject(signal.reason);
        signal.addEventListener('abort', abort, { once: true });
      }),
      operation().then((value) => {
        if (signal.aborted) {
          discard(value);
          signal.throwIfAborted();
        }
        return value;
      })
    ]);
  } finally {
    signal.removeEventListener('abort', abort);
  }
}

function discardBody(response) {
  response.body?.cancel().catch(() => {});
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
      const request = new Request(url, { method, headers, redirect: 'manual', signal: requestSignal });
      return untilAborted(requestSignal, () => binding.fetch(request), discardBody);
    }
  };
}

export function exportSignInRequest(binding, url, method, cookie, deadline) {
  const remaining = deadline - Date.now();
  if (remaining <= 0) return Promise.reject(new ExportLimit('time_limit'));
  const signal = AbortSignal.timeout(Math.min(remaining, 10_000));
  return appClient([binding, url, cookie], signal).request(url, { method, authenticated: !!cookie });
}

async function* chunks(body, signal) {
  if (!body) return;
  const reader = body.getReader();
  let complete = false;
  try {
    while (true) {
      signal.throwIfAborted();
      const { value, done } = await untilAborted(signal, () => reader.read());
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
    if (!complete) reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

async function json(response, limit, signal) {
  if (response.headers.get('content-type')?.split(';')[0] !== 'application/json') {
    discardBody(response);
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
  if (response.status === 204) {
    discardBody(response);
    return null;
  }
  if (response.status === 404) {
    const error = await json(response, 4096, signal);
    if (error?.message === emptyMessage) return null;
    throw invalid();
  }
  const type = response.headers.get('content-type')?.split(';')[0];
  if (response.status !== 200 || type !== contentType) {
    discardBody(response);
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
  const response = await app.request(after ? '/api/export?after=' + after : '/api/export',
    { requestSignal: signal });
  if (response.status !== 200) {
    discardBody(response);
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

// Drop the interrupted item's directory record. It is absent from the archive
// listing even though the local header and bytes already sent are still there.
function omitZipRecord(chunk, index) {
  const view = new DataView(chunk.buffer, chunk.byteOffset, chunk.byteLength);
  const end = chunk.length - 22;
  let offset = 0;
  for (let i = 0; i <= index; i++) {
    if (view.getUint32(offset, true) !== 0x02014b50) throw invalid();
    const length = 46 + view.getUint16(offset + 28, true) +
      view.getUint16(offset + 30, true) + view.getUint16(offset + 32, true);
    if (i === index) {
      if (offset + length > end || view.getUint32(end, true) !== 0x06054b50) throw invalid();
      view.setUint16(end + 8, view.getUint16(end + 8, true) - 1, true);
      view.setUint16(end + 10, view.getUint16(end + 10, true) - 1, true);
      view.setUint32(end + 12, end - length, true);
      chunk.copyWithin(offset, offset + length);
      return chunk.subarray(0, chunk.length - length);
    }
    offset += length;
  }
}

async function editorBytes(app, endpoint, contentType, emptyMessage, signal, remaining) {
  const response = await editorExport(app, endpoint, contentType, emptyMessage, signal);
  if (!response) return [];
  const parts = [];
  let bytes = 0;
  for await (const part of chunks(response.body, signal)) {
    bytes += part.length;
    if (bytes > remaining) throw new ExportLimit('byte_limit');
    if (bytes > MAX_EDITOR_BYTES) throw new ExportLimit('file_limit');
    parts.push(part);
  }
  return parts;
}

async function* archive(apps, accountId, requestId, ctx, options) {
  const { signal, timeout, report, maxBytes, downloads, privacyEmail } = options;
  const mtime = new Date();
  const entries = [];
  const statuses = {};
  const omissions = [];
  let total = 0;
  let fileIndex = 0;
  let interrupted;
  let output = [];
  const zip = new Zip((error, chunk, final) => {
    if (error) throw error;
    output.push(final && interrupted !== undefined ? omitZipRecord(chunk, interrupted) : chunk);
  });
  const flush = function* () {
    yield* output;
    output = [];
  };
  const add = (path) => {
    const file = new ArchiveFile(path);
    file.mtime = mtime;
    zip.add(file);
    fileIndex++;
    return file;
  };
  const omit = (app, error, content, status, details) => {
    const reason = error instanceof ExportLimit ? error.reason : timeout.aborted ? 'time_limit' : 'unavailable';
    statuses[app] = status;
    omissions.push({ app, reason, content, message: limitMessages[reason], ...details });
    if (reason === 'unavailable') ctx.waitUntil(report());
  };
  const drive = apps[2];
  try {
    for (const [index, [app, path, endpoint, contentType, emptyMessage]] of editors.entries()) {
      let parts;
      try {
        signal.throwIfAborted();
        if (!apps[index]) throw invalid();
        parts = await editorBytes(apps[index], endpoint, contentType, emptyMessage, signal, maxBytes - total);
      } catch (error) {
        omit(app, error, app === 'docs' ? 'Saved document' : 'Saved spreadsheet', 'skipped');
        continue;
      }
      if (parts.length === 0) {
        statuses[app] = 'empty';
        continue;
      }
      const file = add(path);
      let bytes = 0;
      for (const part of parts) {
        bytes += part.length;
        file.push(part);
        yield* flush();
      }
      file.push(empty, true);
      yield* flush();
      total += bytes;
      entries.push({ app, path, bytes });
      statuses[app] = 'exported';
    }

    let after = '';
    let lastIncluded;
    let firstOmitted;
    let file;
    try {
      signal.throwIfAborted();
      if (!drive) throw invalid();
      while (true) {
        const page = await drivePage(drive, after, signal);
        for (const entry of page.entries) {
          driveEntry(entry, after);
          const { id, parent, name, kind, size, modifiedAt, trashedAt } = entry;
          firstOmitted = { id, name, kind };
          signal.throwIfAborted();
          if (entries.length >= MAX_ITEMS) throw new ExportLimit('entry_limit');
          after = id;
          const path = kind === 'file' ? 'drive/' + id : null;
          if (path) {
            if (size > maxBytes - total) throw new ExportLimit('byte_limit');
            if (size > MAX_DRIVE_BYTES) throw new ExportLimit('file_limit');
            const response = await drive.request(downloadPath(entry.download, id, accountId), { authenticated: false });
            if (response.status !== 200 || (!response.body && size !== 0)) {
              discardBody(response);
              throw invalid();
            }
            let bytes = 0;
            for await (const part of chunks(response.body, signal)) {
              bytes += part.length;
              if (bytes > size) throw invalid();
              file ??= add(path);
              file.push(part);
              yield* flush();
            }
            if (bytes !== size) throw invalid();
            file ??= add(path);
            file.push(empty, true);
            yield* flush();
            file = undefined;
            total += bytes;
          }
          // Stable archive paths keep the display name and hierarchy in the
          // manifest without exposing signed download URLs.
          entries.push({ app: 'drive', id, parent, name, kind, path, bytes: size, modifiedAt, trashedAt });
          lastIncluded = id;
          firstOmitted = undefined;
        }
        if (!page.next) break;
        if (entries.length >= MAX_ITEMS) {
          // Give the member the first omitted name at a page boundary if the
          // next listing arrives promptly. The archive is already at its cap.
          const lookupSignal = AbortSignal.any([signal, AbortSignal.timeout(2000)]);
          try {
            const nextPage = await drivePage(drive, after, lookupSignal);
            const entry = nextPage.entries[0];
            driveEntry(entry, after);
            firstOmitted = { id: entry.id, name: entry.name, kind: entry.kind };
          } catch {
            // The previous page establishes that there are more entries.
          }
          throw new ExportLimit('entry_limit');
        }
      }
      statuses.drive = lastIncluded ? 'exported' : 'empty';
    } catch (error) {
      if (file) {
        interrupted = fileIndex - 1;
        file.interrupted = true;
        file.push(empty, true);
        yield* flush();
      }
      omit('drive', error, lastIncluded ? 'Remaining Drive files and folders' : 'Drive files and folders',
        lastIncluded ? 'partial' : 'skipped', {
          firstOmitted, afterEntryId: lastIncluded,
          ...(file && { interruptedFile: { path: file.filename,
            message: 'If your ZIP tool extracts this interrupted file, discard it and use the Drive download.' } })
        });
    }

    const manifest = add('manifest.json');
    manifest.push(encoder.encode(JSON.stringify({
      version: 1, requestId, generatedAt: mtime.toISOString(), apps: statuses, omissions,
      recovery: { message: 'Use the app download for missing content, or email the privacy contact with your request ID.',
        downloads, privacyEmail, responseTime: 'Within one month (45 days for US state requests).' }
    }, null, 2).slice(0, -2) + ',\n  "entries": [\n'));
    yield* flush();
    for (const [index, entry] of entries.entries()) {
      manifest.push(encoder.encode((index ? ',\n' : '') + '    ' + JSON.stringify(entry)));
      yield* flush();
    }
    manifest.push(encoder.encode('\n  ]\n}\n'), true);
    yield* flush();
    zip.end();
    yield* flush();
  } finally {
    zip.terminate();
  }
}

export async function exportArchive(connections, accountId, requestId, ctx, {
  deadline = Date.now() + EXPORT_MS, maxBytes = MAX_BYTES, downloads, privacyEmail
} = {}) {
  const cancelled = new AbortController();
  const remaining = deadline - Date.now();
  const timeout = remaining > 0 ? AbortSignal.timeout(remaining) : AbortSignal.abort(new ExportLimit('time_limit'));
  const signal = AbortSignal.any([cancelled.signal, timeout]);
  const apps = connections.map((connection) => connection ? appClient(connection, signal) : null);
  const drive = apps[2];
  const report = () => ctx.exports.default.writeRequestId(requestId, true);
  let cleanup;
  const finish = () => cleanup ??= (async () => {
    cancelled.abort();
    if (!drive) return;
    try {
      const response = await drive.request('/?/signOut', {
        method: 'POST', requestSignal: AbortSignal.timeout(5000)
      });
      discardBody(response);
      if (response.status !== 303) await report();
    } catch {
      await report();
    }
  })();
  const iterator = archive(apps, accountId, requestId, ctx, { signal, timeout, report, maxBytes, downloads, privacyEmail });
  const body = new ReadableStream({
    async pull(controller) {
      try {
        const { value, done } = await iterator.next();
        if (cancelled.signal.aborted) return;
        if (done) {
          ctx.waitUntil(finish());
          controller.close();
        } else {
          controller.enqueue(value);
        }
      } catch {
        if (cancelled.signal.aborted) return;
        ctx.waitUntil(Promise.allSettled([report(), finish()]));
        controller.error(new Error('Content download interrupted. Request ID ' + requestId));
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
