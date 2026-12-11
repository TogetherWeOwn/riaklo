import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { test } from 'node:test';
import { crc32 } from 'node:zlib';
import { unzipSync } from 'fflate';
import { exportArchive } from '../src/auth/export.mjs';

const requestId = 'a'.repeat(32);
const id = '00000000-0000-0000-0000-000000000001';
const account = '1'.repeat(64);
const otherAccount = '2'.repeat(64);
const decoder = new TextDecoder();
const recovery = {
  privacyEmail: 'privacy@example.test',
  downloads: { docs: 'https://docs.example.test/export', sheets: 'https://sheets.example.test/support/export',
    drive: 'https://drive.example.test/support/export' }
};
const entryId = (i) => '00000000-0000-0000-0000-' + i.toString(16).padStart(12, '0');

function fixture({
  member = account, grantAccount = member, size = 5, sheetsMissing = false,
  docsMissing = false, docsUnavailable = false, docsBody, foreignRedirect = false,
  driveFolders, driveBody, maxBytes, deadline, missingConnection
} = {}) {
  const calls = [];
  const reports = [];
  const background = [];
  const ctx = {
    exports: { default: { async writeRequestId(id, isError) { reports.push([id, isError]); } } },
    waitUntil(task) { background.push(task); }
  };
  const editor = (app, content, type) => async (request) => {
    assert.equal(request.headers.get('cookie'), app + '=' + member);
    if (app === 'docs' && docsUnavailable) {
      return Response.json({ message: 'Page unavailable.' }, { status: 404 });
    }
    if (app === 'docs' && docsMissing) {
      return Response.json({ message: 'Save a document before exporting.' }, { status: 404 });
    }
    if (app === 'sheets' && sheetsMissing) {
      return Response.json({ message: 'Save a sheet before exporting.' }, { status: 404 });
    }
    return new Response(app === 'docs' && docsBody ? docsBody : content, { headers: { 'content-type': type } });
  };
  const drive = async (request) => {
    const url = new URL(request.url);
    if (url.pathname === '/api/export') {
      assert.equal(request.headers.get('cookie'), 'drive=' + member);
      if (driveFolders !== undefined) {
        const after = Number.parseInt(url.searchParams.get('after')?.slice(-12) ?? '0', 16);
        const last = Math.min(driveFolders, after + 50);
        const entries = Array.from({ length: last - after }, (_, i) => ({
          id: entryId(after + i + 1), name: 'Folder ' + (after + i + 1), kind: 'folder',
          parent: null, modifiedAt: 123, trashedAt: null, size: 0, download: null
        }));
        return Response.json({ version: 1, origin: url.origin, entries,
          next: last < driveFolders ? '/api/export?after=' + entryId(last) : null });
      }
      return Response.json({
        version: 1, origin: url.origin, next: null,
        entries: [{
          id, name: '../résumé.txt', kind: 'file', parent: null, modifiedAt: 123,
          trashedAt: null, size,
          download: '/api/export/download?' + new URLSearchParams({
            account: grantAccount, id, expires: '2000000000000', signature: 'a'.repeat(64)
          })
        }]
      });
    }
    if (url.pathname === '/api/export/download') {
      assert.equal(request.headers.get('cookie'), null);
      assert.equal(request.redirect, 'manual');
      if (foreignRedirect) return Response.redirect('https://outside.example/export', 302);
      return new Response(driveBody ?? (member === account ? 'alpha' : 'bravo'));
    }
    assert.equal(url.search, '?/signOut');
    assert.equal(request.headers.get('cookie'), 'drive=' + member);
    return new Response(null, { status: 303 });
  };
  const connections = [
    ['docs', editor('docs', '# Document ' + member[0], 'text/markdown')],
    ['sheets', editor('sheets', 'cell,' + member[0], 'text/csv')],
    ['drive', drive],
  ].map(([app, handler]) => app === missingConnection ? null : [{
    fetch(request) {
      calls.push([app, new URL(request.url).pathname, request.method]);
      return handler(request);
    }
  }, 'https://' + app + '.example.test', app + '=' + member]);
  return {
    calls, reports, background,
    start: () => exportArchive(connections, member, requestId, ctx, { ...recovery, maxBytes, deadline })
  };
}

async function download(f) {
  const result = await f.start();
  const zip = unzipSync(new Uint8Array(await result.arrayBuffer()));
  await Promise.all(f.background);
  return { zip, manifest: JSON.parse(decoder.decode(zip['manifest.json'])) };
}

test('round-trips both members independently and preserves names without unsafe paths or grants', async () => {
  for (const [member, content] of [[account, 'alpha'], [otherAccount, 'bravo']]) {
    const f = fixture({ member });
    const response = await f.start();
    assert.equal(response.headers.get('content-disposition'), `attachment; filename="suite-export-${requestId}.zip"`);
    const zip = unzipSync(new Uint8Array(await response.arrayBuffer()));
    const manifest = JSON.parse(decoder.decode(zip['manifest.json']));
    assert.equal(manifest.requestId, requestId);
    assert.deepEqual(manifest.apps, { drive: 'exported', docs: 'exported', sheets: 'exported' });
    assert.equal(manifest.entries.length, 3);
    const file = manifest.entries.find(({ app }) => app === 'drive');
    assert.equal(file.name, '../résumé.txt');
    assert.equal(file.path, 'drive/' + id);
    assert.deepEqual(Object.keys(zip).sort(), ['docs/document.md', file.path, 'manifest.json', 'sheets/sheet.csv']);
    assert.equal(decoder.decode(zip[file.path]), content);
    assert.equal(decoder.decode(zip['docs/document.md']), '# Document ' + member[0]);
    assert.equal(decoder.decode(zip['sheets/sheet.csv']), 'cell,' + member[0]);
    const manifestText = decoder.decode(zip['manifest.json']);
    assert.ok(!manifestText.includes('signature') && !manifestText.includes(member));
    await Promise.all(f.background);
    assert.equal(f.calls.at(-1)[2], 'POST');
    assert.deepEqual(f.reports, []);
  }
});

test('rejects a foreign grant before redemption and finishes the other apps', async () => {
  const f = fixture({ grantAccount: otherAccount });
  const { zip, manifest } = await download(f);
  assert.equal(zip['drive/' + id], undefined);
  assert.deepEqual(manifest.apps, { drive: 'skipped', docs: 'exported', sheets: 'exported' });
  assert.ok(!f.calls.some(([, path]) => path === '/api/export/download'));
  assert.deepEqual(f.reports, [[requestId, true]]);
});

test('omits redirected and truncated files from the finished ZIP', async () => {
  for (const options of [{ foreignRedirect: true }, { size: 6 }]) {
    const f = fixture(options);
    const { zip, manifest } = await download(f);
    assert.deepEqual(Object.keys(zip).sort(), ['docs/document.md', 'manifest.json', 'sheets/sheet.csv']);
    assert.equal(manifest.entries.length, 2);
    assert.equal(manifest.omissions[0].reason, 'unavailable');
    assert.equal(manifest.omissions[0].firstOmitted.id, id);
    assert.deepEqual(f.reports, [[requestId, true]]);
  }
});

test('marks an interrupted local ZIP record as damaged for sequential readers', async () => {
  const f = fixture({ size: 6 });
  const result = await f.start();
  const bytes = Buffer.from(await result.arrayBuffer());
  await Promise.all(f.background);
  const path = 'drive/' + id;
  const localHeader = bytes.indexOf(path) - 30;
  assert.equal(bytes.readUInt32LE(localHeader), 0x04034b50);
  const bodyStart = localHeader + 30 + bytes.readUInt16LE(localHeader + 26) + bytes.readUInt16LE(localHeader + 28);
  const dataDescriptor = bodyStart + 5;
  assert.equal(bytes.readUInt32LE(dataDescriptor), 0x08074b50);
  assert.notEqual(bytes.readUInt32LE(dataDescriptor + 4), crc32(bytes.subarray(bodyStart, dataDescriptor)));
  const zip = unzipSync(bytes);
  assert.equal(zip[path], undefined);
  const manifest = JSON.parse(decoder.decode(zip['manifest.json']));
  assert.equal(manifest.omissions[0].interruptedFile.path, path);
});

test('records an empty account and returns a manifest even when all apps are empty', async () => {
  const { zip, manifest } = await download(fixture({ docsMissing: true, sheetsMissing: true, driveFolders: 0 }));
  assert.deepEqual(Object.keys(zip), ['manifest.json']);
  assert.deepEqual(manifest.apps, { docs: 'empty', sheets: 'empty', drive: 'empty' });
  assert.deepEqual(manifest.omissions, []);
});

test('skips an unavailable editor, a failed sign-in, and an editor body that fails mid-read', async () => {
  const docsBody = new ReadableStream({
    start(controller) { controller.enqueue(new TextEncoder().encode('partial')); },
    pull(controller) { controller.error(new Error('synthetic read failure')); }
  });
  for (const options of [{ docsUnavailable: true }, { missingConnection: 'docs' }, { docsBody }]) {
    const f = fixture(options);
    const { zip, manifest } = await download(f);
    assert.equal(zip['docs/document.md'], undefined);
    assert.deepEqual(manifest.apps, { docs: 'skipped', sheets: 'exported', drive: 'exported' });
    assert.equal(manifest.omissions[0].reason, 'unavailable');
    assert.deepEqual(f.reports, [[requestId, true]]);
  }
});

test('stops at 2,000 entries and identifies the first excluded item and next steps', async () => {
  const { manifest } = await download(fixture({ driveFolders: 2001 }));
  assert.equal(manifest.entries.length, 2000);
  assert.equal(manifest.apps.drive, 'partial');
  assert.deepEqual(manifest.omissions[0].firstOmitted, {
    id: entryId(1999), name: 'Folder 1999', kind: 'folder'
  });
  assert.equal(manifest.omissions[0].reason, 'entry_limit');
  assert.deepEqual(manifest.recovery.downloads, recovery.downloads);
  assert.equal(manifest.recovery.privacyEmail, recovery.privacyEmail);

  const exact = await download(fixture({ driveFolders: 1998 }));
  assert.equal(exact.manifest.entries.length, 2000);
  assert.deepEqual(exact.manifest.omissions, []);

  const boundary = await download(fixture({ docsMissing: true, sheetsMissing: true, driveFolders: 2001 }));
  assert.equal(boundary.manifest.entries.length, 2000);
  assert.equal(boundary.manifest.omissions[0].firstOmitted.id, entryId(2001));
});

test('enforces the byte budget before redeeming a Drive grant', async () => {
  const f = fixture({ maxBytes: 20 });
  const { zip, manifest } = await download(f);
  assert.deepEqual(Object.keys(zip).sort(), ['docs/document.md', 'manifest.json', 'sheets/sheet.csv']);
  assert.equal(manifest.omissions[0].reason, 'byte_limit');
  assert.equal(manifest.omissions[0].firstOmitted.name, '../résumé.txt');
  assert.ok(!f.calls.some(([, path]) => path === '/api/export/download'));
});

test('finalizes the ZIP on deadline even when a Drive body stops responding', async () => {
  const keepAlive = setTimeout(() => {}, 1000);
  try {
    const driveBody = new ReadableStream({
      start(controller) { controller.enqueue(new TextEncoder().encode('alp')); }
    });
    const { zip, manifest } = await download(fixture({ driveBody, deadline: Date.now() + 50 }));
    assert.deepEqual(Object.keys(zip).sort(), ['docs/document.md', 'manifest.json', 'sheets/sheet.csv']);
    assert.equal(manifest.omissions[0].reason, 'time_limit');
    assert.equal(manifest.omissions[0].firstOmitted.id, id);
  } finally {
    clearTimeout(keepAlive);
  }
});

test('the scheduled SQL retains the cooldown until 24 hours and account deletion still cascades', () => {
  const db = new DatabaseSync(':memory:');
  const migrations = new URL('../migrations/', import.meta.url);
  for (const file of readdirSync(migrations).sort()) db.exec(readFileSync(new URL(file, migrations), 'utf8'));
  let now = 100_000;
  db.function('unixepoch', () => now);
  db.exec(`
    INSERT INTO accounts (sub, email, created_at) VALUES
      ('expired', 'expired@example.test', 0), ('recent', 'recent@example.test', 0);
    INSERT INTO suite_export_limits VALUES
      ('expired', unixepoch() - 86400 + 600 + 1),
      ('recent', unixepoch() + 600);
  `);
  const prune = db.prepare(readFileSync(new URL('../src/auth/prune_export_limits.sql', import.meta.url), 'utf8'));
  assert.equal(prune.run({ '?1': 600 }).changes, 0);
  now++;
  assert.equal(prune.run({ '?1': 600 }).changes, 1);
  const remaining = () => db.prepare('SELECT sub FROM suite_export_limits').all().map(({ sub }) => sub);
  assert.deepEqual(remaining(), ['recent']);
  db.exec("DELETE FROM accounts WHERE sub = 'recent'");
  assert.deepEqual(remaining(), []);
  db.close();
});

test('the cooldown grants one export per member every 600 seconds', () => {
  const db = new DatabaseSync(':memory:');
  const migrations = new URL('../migrations/', import.meta.url);
  for (const file of readdirSync(migrations).sort()) db.exec(readFileSync(new URL(file, migrations), 'utf8'));
  let now = 100_000;
  db.function('unixepoch', () => now);
  db.exec(`
    INSERT INTO accounts (sub, email, created_at) VALUES
      ('first', 'first@example.test', 0), ('second', 'second@example.test', 0);
  `);
  const grant = db.prepare(readFileSync(new URL('../src/auth/grant_export.sql', import.meta.url), 'utf8'));
  const granted = (sub) => grant.get(sub, 600)?.granted === 1;
  assert.equal(granted('first'), true);
  assert.equal(granted('first'), false);
  assert.equal(granted('second'), true);
  now += 599;
  assert.equal(granted('first'), false);
  now++;
  assert.equal(granted('first'), true);
  assert.equal(granted('first'), false);
  db.close();
});

test('cancellation closes the Drive session without starting a file download', async () => {
  const f = fixture();
  const result = await f.start();
  await result.body.cancel();
  assert.ok(!f.calls.some(([, path]) => path === '/api/export/download'));
  assert.equal(f.calls.at(-1)[2], 'POST');
});
