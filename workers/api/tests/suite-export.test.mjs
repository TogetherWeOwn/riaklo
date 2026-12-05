import assert from 'node:assert/strict';
import { test } from 'node:test';
import { unzipSync } from 'fflate';
import { exportArchive } from '../src/auth/export.mjs';

const requestId = 'a'.repeat(32);
const id = '00000000-0000-0000-0000-000000000001';
const account = '1'.repeat(64);
const otherAccount = '2'.repeat(64);
const decoder = new TextDecoder();

function fixture({
  member = account, grantAccount = member, size = 5, sheetsMissing = false,
  docsUnavailable = false, foreignRedirect = false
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
    if (app === 'sheets' && sheetsMissing) {
      return Response.json({ message: 'Save a sheet before exporting.' }, { status: 404 });
    }
    return new Response(content, { headers: { 'content-type': type } });
  };
  const drive = async (request) => {
    const url = new URL(request.url);
    if (url.pathname === '/api/export') {
      assert.equal(request.headers.get('cookie'), 'drive=' + member);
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
      return new Response(member === account ? 'alpha' : 'bravo');
    }
    assert.equal(url.search, '?/signOut');
    assert.equal(request.headers.get('cookie'), 'drive=' + member);
    return new Response(null, { status: 303 });
  };
  const connections = [
    ['docs', editor('docs', '# Document ' + member[0], 'text/markdown')],
    ['sheets', editor('sheets', 'cell,' + member[0], 'text/csv')],
    ['drive', drive],
  ].map(([app, handler]) => [{
    fetch(request) {
      calls.push([app, new URL(request.url).pathname, request.method]);
      return handler(request);
    }
  }, 'https://' + app + '.example.test', app + '=' + member]);
  return {
    calls, reports, background,
    start: () => exportArchive(connections, member, requestId, ctx)
  };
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

test('rejects a foreign grant before redemption and reports the interrupted ZIP', async () => {
  const f = fixture({ grantAccount: otherAccount });
  const result = await f.start();
  await assert.rejects(result.arrayBuffer(), { message: 'Export interrupted. Request ID ' + requestId });
  await Promise.all(f.background);
  assert.ok(!f.calls.some(([, path]) => path === '/api/export/download'));
  assert.deepEqual(f.reports, [[requestId, true]]);
});

test('rejects redirects and truncated streams without finishing the archive', async () => {
  for (const options of [{ foreignRedirect: true }, { size: 6 }]) {
    const f = fixture(options);
    const result = await f.start();
    await assert.rejects(result.arrayBuffer(), { message: 'Export interrupted. Request ID ' + requestId });
    await Promise.all(f.background);
    assert.deepEqual(f.reports, [[requestId, true]]);
  }
});

test('records an empty editor but fails closed when an editor is unavailable', async () => {
  const empty = fixture({ sheetsMissing: true });
  const result = await empty.start();
  const zip = unzipSync(new Uint8Array(await result.arrayBuffer()));
  assert.equal(zip['sheets/sheet.csv'], undefined);
  assert.equal(JSON.parse(decoder.decode(zip['manifest.json'])).apps.sheets, 'empty');
  await Promise.all(empty.background);

  const unavailable = fixture({ docsUnavailable: true });
  await assert.rejects(unavailable.start(), { message: 'Invalid app export response' });
  await Promise.all(unavailable.background);
  assert.deepEqual(unavailable.calls, [['docs', '/export', 'GET'], ['drive', '/', 'POST']]);
});

test('cancellation closes the Drive session without starting a file download', async () => {
  const f = fixture();
  const result = await f.start();
  await result.body.cancel();
  assert.ok(!f.calls.some(([, path]) => path === '/api/export/download'));
  assert.equal(f.calls.at(-1)[2], 'POST');
});
