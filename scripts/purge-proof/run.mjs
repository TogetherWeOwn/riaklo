// Kofra purge proof for the Privacy & Legal go-live review.
//
// Runs the current Core API, Drive, Docs and Sheets Worker builds with two
// synthetic members, then proves that account erasure, revision compaction and
// incomplete-upload cleanup leave the closed member with no Kofra objects or
// uploads, while the control member's data stays intact until teardown.
// See docs/privacy/purge-proof.md.
import assert from "node:assert/strict";
import { createHash, generateKeyPairSync, randomBytes, randomUUID } from "node:crypto";
import { execFileSync } from "node:child_process";
import { chmodSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { parseArgs } from "node:util";
import { Miniflare, Response, convertV4MiniflareOptions } from "miniflare";
import { unstable_splitSqlQuery } from "wrangler";
import { client, localKofra } from "./s3.mjs";

const root = resolve(dirname(new URL(import.meta.url).pathname), "../..");
const { values: args } = parseArgs({
  options: {
    "kofra-env": { type: "string" },
    "core-site": { type: "string" },
    evidence: { type: "string", default: join(root, ".purge-proof/evidence.json") },
    artifacts: { type: "string", default: join(root, ".purge-proof/artifacts.json") },
  },
});
const compatibilityDate = "2026-12-04";
const DAY = 86_400;
const token = () => randomBytes(32).toString("base64url");
const sha256 = (value) => createHash("sha256").update(value).digest("hex");
const now = () => Math.floor(Date.now() / 1000);
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
const log = (message) => console.log(`[purge-proof] ${message}`);
const artifacts = JSON.parse(readFileSync(args.artifacts, "utf8"));
const startedAt = new Date().toISOString();

// ---- Kofra target ---------------------------------------------------------
function readEnv(file) {
  return Object.fromEntries(readFileSync(file, "utf8").split("\n")
    .filter((line) => /^[A-Z0-9_]+=/.test(line))
    .map((line) => [line.slice(0, line.indexOf("=")), line.slice(line.indexOf("=") + 1).replace(/^"(.*)"$/, "$1")]));
}
const apps = ["drive", "docs", "sheets"];
let kofra;
if (args["kofra-env"]) {
  const env = readEnv(args["kofra-env"]);
  const need = (name) => env[name] || assert.fail(`${name} is missing from the grant file`);
  kofra = {
    mode: "grant", endpoint: need("KOFRA_ENDPOINT"), region: need("KOFRA_REGION"),
    ...Object.fromEntries(apps.map((app) => {
      const key = app.toUpperCase();
      return [app, {
        bucket: need(`KOFRA_${key}_BUCKET`), prefix: need(`KOFRA_${key}_PREFIX`),
        accessKeyId: need(`KOFRA_${key}_ACCESS_KEY_ID`), secretAccessKey: need(`KOFRA_${key}_SECRET_ACCESS_KEY`),
      }];
    })),
  };
  // ListObjectsV2 shows current objects only. With versioning on, deleted
  // objects would survive as noncurrent versions, so the grant must say it is off.
  kofra.versioning = need("KOFRA_BUCKET_VERSIONING");
  if (kofra.versioning !== "disabled") assert.fail("The purge proof needs buckets with versioning never enabled (KOFRA_BUCKET_VERSIONING=disabled).");
  if (env.KOFRA_EXPIRES_AT && Date.parse(env.KOFRA_EXPIRES_AT) < Date.now() + 45 * 60_000) {
    assert.fail("The Kofra grant expires within 45 minutes. Ask for a fresh grant.");
  }
} else {
  // Mirrors the documented grant: one credential per app, multipart for Drive only.
  const scope = (prefix, multipart) => ({
    bucket: "riaklo-purgeproof", prefix, multipart, accessKeyId: "local-" + randomUUID(), secretAccessKey: token(),
  });
  kofra = {
    mode: "local", endpoint: "https://kofra.purge-proof.test", region: "local", versioning: "disabled",
    drive: scope("lanes/drivepurgeproof/", true),
    docs: scope("lanes/docspurgeproof/docs/", false),
    sheets: scope("lanes/sheetspurgeproof/sheets/", false),
  };
  kofra.local = localKofra({ origin: kofra.endpoint, scopes: apps.map((app) => kofra[app]) });
}
const lanes = {
  drive: kofra.drive.prefix.match(/^(lanes\/drivepurgeproof[a-z0-9]*)\/$/)?.[1],
  docs: kofra.docs.prefix.match(/^lanes\/(docspurgeproof[a-z0-9]{0,18})\/docs\/$/)?.[1],
  sheets: kofra.sheets.prefix.match(/^lanes\/(sheetspurgeproof[a-z0-9]{0,16})\/sheets\/$/)?.[1],
};
// Teardown empties each whole lane, so only dedicated purge-proof lanes are accepted.
for (const app of apps) assert.ok(lanes[app], `${app} prefix ${kofra[app].prefix} is not a dedicated purge-proof lane`);
const kofraFetch = kofra.local?.fetch ?? globalThis.fetch;
const s3 = Object.fromEntries(apps.map((app) => [app, client({
  endpoint: kofra.endpoint, region: kofra.region, fetch: kofraFetch, ...kofra[app],
})]));
const kofraOutbound = kofra.local ? { outboundService: kofra.local.fetch } : {};

// ---- Core target ----------------------------------------------------------
const clients = ["drive", "docs", "sheets"].map((id) => ({
  id: `purgeproof-${id}`, name: `Synthetic ${id}`, redirect_uris: [`https://${id}.purge-proof.test/auth/callback`],
}));
let core;
if (args["core-site"]) {
  const site = JSON.parse(readFileSync(args["core-site"], "utf8"));
  const wrangler = join(root, "workers/api/node_modules/.bin/wrangler");
  core = {
    mode: "workers.dev", issuer: site.issuer, keys: site.keys, worker: site.worker,
    fetch: (url, init) => fetch(url, init),
    async sql(statement) {
      const output = execFileSync(wrangler, [
        "d1", "execute", site.database, "--remote", "--json", "--config", site.config, "--command", statement,
      ], { cwd: join(root, "workers/api"), encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] });
      return JSON.parse(output).at(-1).results;
    },
  };
} else {
  core = {
    mode: "local", issuer: "https://core.purge-proof.test",
    keys: { publisher: token(), consumers: Object.fromEntries(clients.map(({ id }) => [id, token()])) },
  };
}
const consumerKey = (app) => core.keys.consumers[`purgeproof-${app}`];

// ---- Workers --------------------------------------------------------------
const dirs = Object.fromEntries(Object.entries(artifacts).map(([app, { dir }]) => [app, dir]));
const wasm = (dir) => ({
  compatibilityDate,
  modulesRoot: join(dir, "workers/api/build"),
  modules: [
    { type: "ESModule", path: join(dir, "workers/api/build/index.js") },
    { type: "CompiledWasm", path: join(dir, "workers/api/build/index_bg.wasm") },
  ],
});
const coreConfig = readFileSync(join(root, "workers/api/wrangler.toml"), "utf8");
const appName = coreConfig.match(/^APP_NAME = "([^"]+)"$/m)[1];
const signingKey = generateKeyPairSync("ec", { namedCurve: "prime256v1" }).privateKey.export({ format: "jwk" }).d;
const coreWorker = (name) => ({
  ...wasm(root), name, compatibilityFlags: ["enable_ctx_exports"],
  bindings: {
    APP_NAME: appName, AUTH_ENABLED: "true", AUTH_ISSUER: core.mode === "local" ? core.issuer : "https://core-multipart.purge-proof.test",
    AUTH_TERMS_URL: "https://core.purge-proof.test/legal/terms", AUTH_EMAIL_FROM: "signin@example.test",
    AUTH_STAGING_RECIPIENT: "fixture@example.test", CF_RUM_TOKEN: "0".repeat(32),
    OIDC_CLIENTS: JSON.stringify(clients), OIDC_SIGNING_KEY: signingKey,
    ACCOUNT_CLOSURE_KEYS: JSON.stringify(core.mode === "local" ? core.keys : { publisher: token(), consumers: { [clients[0].id]: token() } }),
    MULTIPART_RETENTION_ENABLED: "true", MULTIPART_RETENTION_ENDPOINT: kofra.endpoint,
    MULTIPART_RETENTION_REGION: kofra.region, MULTIPART_RETENTION_BUCKET: kofra.drive.bucket,
    MULTIPART_RETENTION_PREFIX: kofra.drive.prefix,
    MULTIPART_RETENTION_ACCESS_KEY_ID: kofra.drive.accessKeyId,
    MULTIPART_RETENTION_SECRET_ACCESS_KEY: kofra.drive.secretAccessKey,
  },
  d1Databases: { ACCOUNTS_DB: `${name}-db` },
  ratelimits: { AUTH_RATE: { namespace_id: "1001", simple: { limit: 60, period: 60 } } },
  ...kofraOutbound,
});
// App Workers reach Core either inside this runtime or on the workers.dev site.
let mf;
const toCore = async (request) => {
  const url = new URL(request.url);
  if (url.origin === core.issuer && core.mode === "local") return (await mf.getWorker("core")).fetch(request);
  if (url.origin === core.issuer) {
    // Miniflare's Request class is not Node's, so forward its parts.
    const body = ["GET", "HEAD"].includes(request.method) ? undefined : await request.arrayBuffer();
    // Closure feed reads and acks are idempotent, so retry transient network failures.
    let response;
    for (let attempt = 1; !response; attempt++) {
      response = await fetch(url, { method: request.method, headers: Object.fromEntries(request.headers), body })
        .catch((error) => { if (attempt >= 3) throw error; return sleep(2000 * attempt).then(() => undefined); });
    }
    const headers = new Headers(response.headers);
    for (const name of ["content-encoding", "content-length", "transfer-encoding"]) headers.delete(name);
    return new Response(await response.arrayBuffer(), { status: response.status, headers });
  }
  return new Response(null, { status: 502 });
};
const driveWeb = join(dirs.drive, "web/.svelte-kit/purge-proof-worker");
const appApi = (app, extra) => ({
  ...wasm(dirs[app]), name: `${app}-api`,
  bindings: {
    DATA_LIFECYCLE_ENABLED: "true", REVISION_COMPACTION_ENABLED: "true", ACCOUNT_CLOSURE_CONSUMER_KEY: consumerKey(app),
    CORE_ISSUER: core.issuer, TEST_LANE: lanes[app], GIT_SHA: artifacts[app].commit,
    KOFRA_ENDPOINT: kofra.endpoint, KOFRA_REGION: kofra.region, KOFRA_BUCKET: kofra[app].bucket,
    KOFRA_ACCESS_KEY_ID: kofra[app].accessKeyId, KOFRA_SECRET_ACCESS_KEY: kofra[app].secretAccessKey, ...extra,
  },
  serviceBindings: { CORE_CLOSURES: toCore },
  ...kofraOutbound,
});
const workers = [
  ...(core.mode === "local" ? [coreWorker("core")] : []),
  coreWorker("core-multipart"),
  {
    name: "drive-web", compatibilityDate, compatibilityFlags: ["enable_ctx_exports"], modulesRoot: driveWeb,
    modules: [
      { type: "ESModule", path: join(driveWeb, "worker.js") },
      ...readdirSync(driveWeb).filter((name) => name.endsWith(".html")).map((name) => ({ type: "Text", path: join(driveWeb, name) })),
    ],
    bindings: {
      APP_NAME: "Drive", GIT_SHA: artifacts.drive.commit, PREVIEW_MODE: "library", DRIVE_LIFECYCLE_ENABLED: "true",
      DRIVE_CORE_ISSUER: core.issuer, DRIVE_CORE_CLOSURE_KEY: consumerKey("drive"),
      DRIVE_EXPORT_KEY: randomUUID() + randomUUID(), CF_WEB_ANALYTICS_TOKEN: "0".repeat(32),
    },
    serviceBindings: { DRIVE_STORAGE: "drive-api", ASSETS: () => new Response(null, { status: 404 }) },
    outboundService: toCore,
    d1Databases: { DRIVE_LIBRARY: "drive-db" },
    ratelimits: { SIGNIN_RATE_LIMIT: { namespace_id: "1002", simple: { limit: 20, period: 60 } } },
    durableObjects: {
      PREVIEW_WORKSPACES: { className: "PreviewWorkspace", useSQLite: true },
      DRIVE_UPLOADS: { className: "TransferUpload", useSQLite: true },
    },
  },
  {
    ...wasm(dirs.drive), name: "drive-api",
    bindings: {
      KOFRA_TENANT_ENABLED: "true", KOFRA_ENDPOINT: kofra.endpoint, KOFRA_REGION: kofra.region,
      KOFRA_BUCKET: kofra.drive.bucket, KOFRA_S3_PREFIX: lanes.drive,
      KOFRA_ACCESS_KEY_ID: kofra.drive.accessKeyId, KOFRA_SECRET_ACCESS_KEY: kofra.drive.secretAccessKey,
    },
    ...kofraOutbound,
  },
  { ...appApi("docs", { DOCS_TEST_ENABLED: "true" }), d1Databases: { DOCUMENTS_DB: "docs-db" } },
  { ...appApi("sheets", { SHEETS_TEST_ENABLED: "true" }), d1Databases: { SHEETS_DB: "sheets-db" } },
];

const evidence = {
  purpose: "Kofra purge proof for Privacy & Legal go-live item 1 (synthetic members only)",
  started_at: startedAt,
  artifacts: Object.fromEntries(Object.entries(artifacts).map(([app, { commit, clean }]) => [app, { commit, clean }])),
  kofra: {
    mode: kofra.mode, endpoint_host: new URL(kofra.endpoint).host, bucket_versioning_declared_by_grant: kofra.versioning,
    scopes: Object.fromEntries(apps.map((app) => [app, { bucket: kofra[app].bucket, prefix: kofra[app].prefix }])),
  },
  core: { mode: core.mode, ...(core.worker ? { worker: core.worker } : {}) },
  members: { A: "closes its account", B: "control member, stays open until teardown" },
  steps: [],
};
const step = (name, details) => {
  evidence.steps.push({ step: name, at: new Date().toISOString(), ...details });
  log(`${name}: ${JSON.stringify(details)}`);
};

let members;
mf = new Miniflare(convertV4MiniflareOptions({ workers }));
try {
  await mf.ready;
  const migrate = async (binding, worker, dir) => {
    const db = await mf.getD1Database(binding, worker);
    for (const file of readdirSync(dir).filter((name) => name.endsWith(".sql")).sort()) {
      const statements = unstable_splitSqlQuery(readFileSync(join(dir, file), "utf8"));
      await db.batch(statements.map((statement) => db.prepare(statement)));
    }
    return db;
  };
  const coreMigrations = join(root, "workers/api/migrations");
  const localCore = core.mode === "local" ? await migrate("ACCOUNTS_DB", "core", coreMigrations) : null;
  await migrate("ACCOUNTS_DB", "core-multipart", coreMigrations);
  const db = {
    drive: await migrate("DRIVE_LIBRARY", "drive-web", join(dirs.drive, "web/migrations")),
    docs: await migrate("DOCUMENTS_DB", "docs-api", join(dirs.docs, "workers/api/migrations")),
    sheets: await migrate("SHEETS_DB", "sheets-api", join(dirs.sheets, "workers/api/migrations")),
  };
  if (localCore) {
    core.sql = async (statement) => (await localCore.prepare(statement).all()).results;
    core.fetch = async (url, init) => (await mf.getWorker("core")).fetch(url, init);
  }
  const worker = Object.fromEntries(await Promise.all(
    ["core-multipart", "drive-web", "drive-api", "docs-api", "sheets-api", ...(localCore ? ["core"] : [])]
      .map(async (name) => [name, await mf.getWorker(name)]),
  ));
  const tick = (name, scheduledTime = Date.now()) => worker[name].scheduled({ cron: "*/5 * * * *", scheduledTime });

  // ---- Preflight: every lane starts empty --------------------------------------
  const laneState = async () => Object.fromEntries(await Promise.all(apps.map(async (app) => [app, {
    objects: (await s3[app].listKeys(kofra[app].bucket, kofra[app].prefix)).length,
    ...(app === "drive" ? { incomplete_uploads: (await s3.drive.listUploads(kofra.drive.bucket, kofra.drive.prefix)).length } : {}),
  }])));
  const empty = { drive: { objects: 0, incomplete_uploads: 0 }, docs: { objects: 0 }, sheets: { objects: 0 } };
  const preflight = await laneState();
  assert.deepEqual(preflight, empty, "A granted lane already holds data; use fresh purge-proof lanes");
  step("preflight_prefixes_empty", preflight);

  // ---- Synthetic members ---------------------------------------------------
  members = Object.fromEntries(["A", "B"].map((label) => {
    const sub = token();
    return [label, {
      label, sub, email: `purgeproof-${label.toLowerCase()}-${randomUUID()}@example.test`,
      accountId: sha256(Buffer.concat([
        Buffer.from("billing-oidc-v1\0"), Buffer.from(new BigUint64Array([BigInt(core.issuer.length)]).buffer).reverse(),
        Buffer.from(core.issuer), Buffer.from(sub),
      ])),
      owner: sha256(core.issuer + "\0" + sub),
      drive: [], uploads: [],
    }];
  }));
  const { A, B } = members;
  for (const member of [A, B]) {
    const time = now();
    await core.sql(`INSERT INTO accounts (sub, email, created_at) VALUES ('${member.sub}', '${member.email}', ${time})`);
    await core.sql(`INSERT INTO auth_sessions (token_hash, sub, auth_time, expires_at) VALUES ('${sha256(token())}', '${member.sub}', ${time}, ${time + 7200})`);
  }
  step("core_accounts_created", { members: 2 });

  // ---- Seed member data through the app Workers ------------------------------
  const storage = (key, init) => worker["drive-api"].fetch(`https://storage.internal/objects/${key}`, init);
  const json = async (response) => {
    if (!response.ok) assert.fail(`${response.url} returned ${response.status}: ${(await response.text()).slice(0, 200)}`);
    return response.json();
  };
  for (const member of [A, B]) {
    for (const index of [1, 2]) {
      const key = randomUUID();
      const body = randomBytes(1024 + index);
      const uploadId = await json(await storage(key, { method: "POST" }));
      const etag = await json(await storage(`${key}?uploadId=${encodeURIComponent(uploadId)}&part=1`, { method: "PUT", body }));
      await json(await storage(`${key}?uploadId=${encodeURIComponent(uploadId)}`, {
        method: "POST", body: JSON.stringify({ size: body.length, parts: [{ number: 1, etag }] }),
      }));
      const time = Date.now();
      await db.drive.prepare(`INSERT INTO drive_entries (account_id, id, parent_id, name, kind, size, added_at, modified_at, object_key)
        VALUES (?, ?, NULL, ?, 'file', ?, ?, ?, ?)`).bind(member.accountId, randomUUID(), `synthetic-${index}.bin`, body.length, time, time, key).run();
      member.drive.push(key);
    }
  }
  // An upload whose initiation reply was lost: Kofra holds a part, Drive has no record.
  const abandoned = randomUUID();
  const abandonedId = await json(await storage(abandoned, { method: "POST" }));
  await json(await storage(`${abandoned}?uploadId=${encodeURIComponent(abandonedId)}&part=1`, { method: "PUT", body: randomBytes(2048) }));
  A.uploads.push(`${lanes.drive}/${abandoned}`);

  const saves = { A: 11, B: 2 };
  for (const [app, path, subject] of [["docs", "/document", "x-document-subject"], ["sheets", "/sheet", "x-sheet-subject"]]) {
    const api = worker[`${app}-api`];
    for (const member of [A, B]) {
      const headers = { [subject]: member.sub, "x-request-id": randomUUID() };
      const admitted = await api.fetch(`https://${app}.internal/admission`, { method: "POST", headers });
      assert.equal(admitted.status, 204, `${app} admission returned ${admitted.status}`);
      let revision = "";
      for (let save = 0; save < saves[member.label]; save++) {
        const response = await api.fetch(`https://${app}.internal${path}`, {
          method: "PUT",
          headers: { ...headers, "if-match": revision, "x-write-checked-at": String(now()) },
          body: app === "docs" ? `Synthetic document save ${save}` : `a,b\n${save},${save + 1}\n`,
        });
        revision = (await json(response)).revision;
      }
    }
  }

  const prefixOf = (app, member) => app === "drive" ? `${lanes.drive}/` : `${kofra[app].prefix}${member.owner}/`;
  async function inventory() {
    const result = {};
    for (const member of [A, B]) {
      const driveKeys = new Set(await s3.drive.listKeys(kofra.drive.bucket, kofra.drive.prefix));
      result[member.label] = {
        drive_objects: member.drive.filter((key) => driveKeys.has(`${lanes.drive}/${key}`)).length,
        docs_objects: (await s3.docs.listKeys(kofra.docs.bucket, prefixOf("docs", member))).length,
        sheets_objects: (await s3.sheets.listKeys(kofra.sheets.bucket, prefixOf("sheets", member))).length,
      };
    }
    result.drive_incomplete_uploads = (await s3.drive.listUploads(kofra.drive.bucket, kofra.drive.prefix)).length;
    return result;
  }
  const seeded = await inventory();
  step("member_data_seeded", seeded);
  assert.deepEqual(seeded.A, { drive_objects: 2, docs_objects: 11, sheets_objects: 11 });
  assert.deepEqual(seeded.B, { drive_objects: 2, docs_objects: 2, sheets_objects: 2 });
  assert.equal(seeded.drive_incomplete_uploads, 1);

  // ---- Revision compaction ---------------------------------------------------
  const marked = {};
  for (const app of ["docs", "sheets"]) {
    await tick(`${app}-api`);
    const rows = await db[app].prepare("SELECT owner, compact_after FROM retained_versions WHERE compact_after IS NOT NULL").all();
    marked[app] = rows.results.length;
    assert.ok(rows.results.every((row) => row.owner === A.owner), "Compaction marked a control-member version");
    assert.ok(marked[app] > 0, `${app} marked no versions for compaction`);
  }
  const due = Math.max(...(await Promise.all(["docs", "sheets"].map((app) =>
    db[app].prepare("SELECT max(compact_after) AS due FROM retained_versions").first("due")))));
  log(`waiting ${Math.max(0, due - now() + 2)} s for the compaction read grace`);
  await sleep(Math.max(0, due - now() + 2) * 1000);
  for (const app of ["docs", "sheets"]) await tick(`${app}-api`);
  const compacted = await inventory();
  for (const app of ["docs", "sheets"]) {
    assert.equal(compacted.A[`${app}_objects`], seeded.A[`${app}_objects`] - marked[app], `${app} compaction left marked versions`);
    assert.equal(compacted.B[`${app}_objects`], seeded.B[`${app}_objects`]);
  }
  step("revision_compaction", { versions_marked: marked, after: compacted });

  // ---- Incomplete multipart cleanup ----------------------------------------
  await tick("core-multipart");
  const freshUploads = (await s3.drive.listUploads(kofra.drive.bucket, kofra.drive.prefix)).length;
  assert.equal(freshUploads, 1, "Core aborted an upload younger than 36 hours");
  // The cron judges age by the scheduled time, so a tick 37 hours ahead sees
  // the upload exactly as the production cron would after 37 hours.
  await tick("core-multipart", Date.now() + 37 * 3600_000);
  const agedUploads = (await s3.drive.listUploads(kofra.drive.bucket, kofra.drive.prefix)).length;
  assert.equal(agedUploads, 0, "Core left an upload older than 36 hours");
  step("incomplete_upload_cleanup", { uploads_before: 1, after_current_tick: freshUploads, after_tick_at_plus_37h: agedUploads });

  // ---- Account erasure -------------------------------------------------------
  // The member asked to close 30 days ago and the export window has elapsed.
  const closureId = token();
  const elapsed = now() - 300;
  await core.sql(`INSERT INTO account_closure_windows (id, sub, delete_after) VALUES ('${closureId}', '${A.sub}', ${elapsed})`);
  for (const { id } of clients) {
    await core.sql(`INSERT INTO account_closure_window_deliveries (closure_id, client_id) VALUES ('${closureId}', '${id}')`);
  }
  const coreState = async (member) => ({
    account: (await core.sql(`SELECT count(*) AS n FROM accounts WHERE sub = '${member.sub}'`))[0].n,
    sessions: (await core.sql(`SELECT count(*) AS n FROM auth_sessions WHERE sub = '${member.sub}'`))[0].n,
    tombstone: (await core.sql(`SELECT count(*) AS n FROM account_tombstones WHERE sub = '${member.sub}'`))[0].n,
    closures: (await core.sql(`SELECT count(*) AS n FROM account_closures WHERE sub = '${member.sub}'`))[0].n,
    pending_deliveries: (await core.sql(`SELECT count(*) AS n FROM account_closure_deliveries d
      JOIN account_closures c ON c.id = d.closure_id WHERE c.sub = '${member.sub}'`))[0].n,
  });
  if (localCore) await tick("core");
  for (let wait = 0; (await coreState(A)).account; wait++) {
    assert.ok(wait < 30, "Core did not erase the account within 15 minutes");
    await sleep(30_000); // The workers.dev Core cron runs every minute.
  }
  const erased = await coreState(A);
  assert.deepEqual(erased, { account: 0, sessions: 0, tombstone: 1, closures: 1, pending_deliveries: 3 });
  step("core_account_erased", { member_A: erased, member_B: await coreState(B), elapsed_window_seconds: now() - elapsed });

  let ticks = 0;
  for (; (await coreState(A)).pending_deliveries; ticks++) {
    assert.ok(ticks < 10, "App purges did not finish within 10 ticks");
    for (const name of ["drive-web", "docs-api", "sheets-api"]) await tick(name).catch((error) => log(`${name} tick: ${error.message}`));
  }
  const purged = await inventory();
  const coreAfter = await coreState(A);
  assert.deepEqual(purged.A, { drive_objects: 0, docs_objects: 0, sheets_objects: 0 });
  assert.deepEqual(purged.B, compacted.B);
  assert.equal(purged.drive_incomplete_uploads, 0);
  assert.deepEqual(coreAfter, { account: 0, sessions: 0, tombstone: 1, closures: 0, pending_deliveries: 0 });
  // The lanes started empty, so every remaining key must belong to member B.
  const otherKeys = {};
  for (const app of apps) {
    const keys = await s3[app].listKeys(kofra[app].bucket, kofra[app].prefix);
    const isB = app === "drive"
      ? (key) => B.drive.some((k) => key === `${lanes.drive}/${k}`)
      : (key) => key.startsWith(prefixOf(app, B));
    otherKeys[app] = keys.filter((key) => !isB(key)).length;
  }
  assert.deepEqual(otherKeys, { drive: 0, docs: 0, sheets: 0 }, "A lane still holds keys that are not member B's");
  const count = (database, table, column, value) =>
    database.prepare(`SELECT count(*) AS n FROM ${table} WHERE ${column} = ?`).bind(value).first("n");
  const appRows = { drive: 0, docs: 0, sheets: 0 };
  for (const table of ["drive_entries", "drive_usage", "drive_shares", "drive_active_restrictions",
    "drive_beta_members", "drive_invitations", "drive_preview_enrollment"]) {
    appRows.drive += await count(db.drive, table, "account_id", A.accountId);
  }
  for (const [app, heads] of [["docs", "documents"], ["sheets", "sheets"]]) {
    for (const table of [heads, "retained_versions", "admissions", "erasures"]) appRows[app] += await count(db[app], table, "owner", A.owner);
  }
  assert.deepEqual(appRows, { drive: 0, docs: 0, sheets: 0 });
  step("member_prefixes_empty_after_erasure", {
    app_ticks: ticks, member_A: purged.A, member_B_unchanged: purged.B,
    drive_incomplete_uploads: purged.drive_incomplete_uploads, core: coreAfter,
    app_metadata_rows_A: appRows, lane_keys_not_member_B: otherKeys,
    member_A_prefixes_listed: { docs: `${kofra.docs.prefix}<member-A>/`, sheets: `${kofra.sheets.prefix}<member-A>/`, drive: kofra.drive.prefix },
  });

  // ---- Teardown --------------------------------------------------------------
  // The lanes were empty at preflight, so this removes only the run's own objects.
  for (const app of apps) {
    for (const key of await s3[app].listKeys(kofra[app].bucket, kofra[app].prefix)) await s3[app].delete(kofra[app].bucket, key);
  }
  for (const upload of await s3.drive.listUploads(kofra.drive.bucket, kofra.drive.prefix)) {
    await s3.drive.abort(kofra.drive.bucket, upload.key, upload.uploadId);
  }
  const final = await laneState();
  assert.deepEqual(final, empty);
  if (core.mode !== "local") await core.sql(`DELETE FROM accounts WHERE sub = '${B.sub}'`);
  step("teardown_prefixes_empty", final);
  if (kofra.local) evidence.kofra.local_request_counts = kofra.local.counts;
  evidence.result = "pass";
} catch (error) {
  evidence.result = "fail";
  evidence.error = String(error.message);
  // The terminal gets the stack and cause, while the evidence keeps the redacted message.
  console.error(error.stack, error.cause ?? "");
  process.exitCode = 1;
} finally {
  evidence.finished_at = new Date().toISOString();
  await mf.dispose();
  // Evidence must not link to a member or credential. Any hit is redacted and fails the run.
  const identifiers = [kofra.drive, kofra.docs, kofra.sheets].flatMap((s) => [s.accessKeyId, s.secretAccessKey])
    .concat(Object.values(members ?? {}).flatMap((m) => [m.sub, m.email, m.accountId, m.owner]));
  // Redact inside string values so the serialized evidence always stays valid JSON.
  let hits = 0;
  const scrub = (value) => {
    if (typeof value === "string") {
      let out = value;
      for (const id of identifiers) if (out.includes(id)) { hits++; out = out.replaceAll(id, "<redacted>"); }
      return out.replace(/[A-Za-z0-9_-]{43}/g, "<redacted>").replace(/[a-f0-9]{64}/g, "<redacted>")
        .replace(/[\w.+-]+@[\w.-]+\.[a-z]+/gi, "<redacted>");
    }
    if (Array.isArray(value)) return value.map(scrub);
    if (value && typeof value === "object") {
      return Object.fromEntries(Object.entries(value).map(([k, v]) => [scrub(k), scrub(v)]));
    }
    return value;
  };
  const redacted = scrub(evidence);
  if (hits) {
    redacted.result = evidence.result = "fail";
    redacted.redaction = `${hits} member or credential identifiers had to be removed from this evidence`;
    process.exitCode = 1;
  }
  const text = JSON.stringify(redacted, null, 2) + "\n";
  writeFileSync(args.evidence, text);
  chmodSync(args.evidence, 0o600);
  log(`${evidence.result}: evidence written to ${args.evidence}`);
}
