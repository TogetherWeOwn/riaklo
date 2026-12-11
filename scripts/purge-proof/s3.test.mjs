import assert from 'node:assert/strict';
import { test } from 'node:test';
import { client, localKofra } from './s3.mjs';

const endpoint = 'https://kofra.example.test';
const bucket = 'riaklo-purgeproof';
const scope = (prefix, multipart) => ({ bucket, prefix, multipart, accessKeyId: `local-${prefix}`, secretAccessKey: 'secret' });

test('the local Kofra stand-in allows only the documented grant', async () => {
  const drive = scope('lanes/drive/', true);
  const docs = scope('lanes/docs/', false);
  const kofra = localKofra({ origin: endpoint, scopes: [drive, docs] });
  const as = (grant) => client({ endpoint, region: 'local', fetch: kofra.fetch, ...grant });
  const denied = /returned 403 \(AccessDenied\)/;

  await as(drive).put(bucket, 'lanes/drive/a', 'x');
  await as(docs).put(bucket, 'lanes/docs/a', 'x');
  assert.deepEqual(await as(drive).listKeys(bucket, 'lanes/drive/'), ['lanes/drive/a']);
  const upload = await as(drive).initiate(bucket, 'lanes/drive/big');
  assert.deepEqual(await as(drive).listUploads(bucket, 'lanes/drive/'), [{ key: 'lanes/drive/big', uploadId: upload }]);

  await assert.rejects(as({ ...docs, accessKeyId: 'unknown' }).put(bucket, 'lanes/docs/b', 'x'), /returned 403 \(InvalidAccessKeyId\)/);
  await assert.rejects(as(docs).put(bucket, 'lanes/drive/b', 'x'), denied);
  await assert.rejects(as(docs).listKeys(bucket, 'lanes/drive/'), denied);
  await assert.rejects(as(drive).put(bucket, 'lanes/b', 'x'), denied);
  await assert.rejects(as(drive).listKeys(bucket, 'lanes/'), denied);
  await assert.rejects(as(docs).initiate(bucket, 'lanes/docs/big'), denied);
  await assert.rejects(as(docs).listUploads(bucket, 'lanes/docs/'), denied);
});
