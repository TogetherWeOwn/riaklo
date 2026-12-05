// Minimal Kofra customer S3 access for the purge proof: a SigV4 client for the
// harness's own scoped LIST, seed and teardown requests, and a local Kofra
// stand-in that the app Workers reach through Miniflare's outbound service.
import { createHash, createHmac, randomUUID } from "node:crypto";

const sha256 = (data) => createHash("sha256").update(data).digest("hex");
const hmac = (key, data) => createHmac("sha256", key).update(data).digest();
// Listings ask for encoding-type=url, so keys come back percent-encoded.
const decodeKey = (value) => decodeURIComponent(value.replaceAll("+", " "));
const encode = (value) =>
  encodeURIComponent(value).replace(/[!'()*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase());

export function client({ endpoint, region, accessKeyId, secretAccessKey, fetch = globalThis.fetch }) {
  const origin = new URL(endpoint).origin;
  async function send(method, bucket, key, query = {}, body = new Uint8Array()) {
    const path = "/" + [bucket, ...(key ? key.split("/") : [])].map(encode).join("/");
    const params = Object.entries(query).sort(([a], [b]) => (a < b ? -1 : 1));
    const search = params.map(([k, v]) => `${encode(k)}=${encode(v)}`).join("&");
    const url = new URL(origin + path + (search ? "?" + search : ""));
    const time = new Date().toISOString().replace(/[-:]|\.\d{3}/g, "");
    const day = time.slice(0, 8);
    const payload = sha256(body);
    const headers = { host: url.host, "x-amz-content-sha256": payload, "x-amz-date": time };
    const signed = Object.keys(headers).sort().join(";");
    const lines = Object.keys(headers).sort().map((h) => `${h}:${headers[h]}\n`).join("");
    const canonical = [method, path, search, lines, signed, payload].join("\n");
    const scope = `${day}/${region}/s3/aws4_request`;
    const toSign = ["AWS4-HMAC-SHA256", time, scope, sha256(canonical)].join("\n");
    let signing = hmac("AWS4" + secretAccessKey, day);
    for (const part of [region, "s3", "aws4_request"]) signing = hmac(signing, part);
    const signature = createHmac("sha256", signing).update(toSign).digest("hex");
    delete headers.host;
    headers.authorization = `AWS4-HMAC-SHA256 Credential=${accessKeyId}/${scope}, SignedHeaders=${signed}, Signature=${signature}`;
    const response = await fetch(url, { method, headers, body: method === "GET" || method === "HEAD" ? undefined : body });
    const text = method === "HEAD" ? "" : await response.text();
    if (!response.ok && !(method === "DELETE" && response.status === 404)) {
      const code = text.match(/<Code>([^<]+)<\/Code>/)?.[1] ?? "unknown";
      throw new Error(`Kofra ${method} returned ${response.status} (${code})`);
    }
    return { status: response.status, headers: response.headers, text };
  }
  const tags = (xml, name) => [...xml.matchAll(new RegExp(`<${name}>([\\s\\S]*?)</${name}>`, "g"))].map((m) => m[1]);
  const tag = (xml, name) => tags(xml, name)[0];
  return {
    put: (bucket, key, body) => send("PUT", bucket, key, {}, Buffer.from(body)),
    delete: (bucket, key) => send("DELETE", bucket, key),
    async listKeys(bucket, prefix) {
      const keys = [];
      let token;
      do {
        const { text } = await send("GET", bucket, "", {
          "list-type": "2", prefix, "max-keys": "1000", "encoding-type": "url",
          ...(token ? { "continuation-token": token } : {}),
        });
        keys.push(...tags(text, "Key").map(decodeKey));
        token = tag(text, "IsTruncated") === "true" ? tag(text, "NextContinuationToken") : undefined;
        if (tag(text, "IsTruncated") === "true" && !token) throw new Error("Kofra truncated a listing without a token");
      } while (token);
      return keys;
    },
    async listUploads(bucket, prefix) {
      const uploads = [];
      let marker = {};
      for (;;) {
        const { text } = await send("GET", bucket, "", {
          uploads: "", prefix, "max-uploads": "1000", "encoding-type": "url", ...marker,
        });
        uploads.push(...tags(text, "Upload").map((u) => ({ key: decodeKey(tag(u, "Key")), uploadId: tag(u, "UploadId") })));
        if (tag(text, "IsTruncated") !== "true") return uploads;
        const [keyMarker, uploadMarker] = [tag(text, "NextKeyMarker"), tag(text, "NextUploadIdMarker")];
        if (!keyMarker || !uploadMarker) throw new Error("Kofra truncated an upload listing without markers");
        marker = { "key-marker": decodeKey(keyMarker), "upload-id-marker": uploadMarker };
      }
    },
    async initiate(bucket, key) {
      return tag((await send("POST", bucket, key, { uploads: "" })).text, "UploadId");
    },
    async uploadPart(bucket, key, uploadId, partNumber, body) {
      return (await send("PUT", bucket, key, { partNumber: String(partNumber), uploadId }, Buffer.from(body))).headers.get("etag");
    },
    abort: (bucket, key, uploadId) => send("DELETE", bucket, key, { uploadId }),
  };
}

// The stand-in accepts only what the documented grant allows: each scope's own
// credential, keys inside its prefix and, where granted, multipart operations.
// A Worker or harness step that needs more than the grant fails the run.
export function localKofra({ origin, scopes }) {
  const objects = new Map();
  const uploads = new Map();
  const counts = {};
  const xml = (body, status = 200) => new Response(`<?xml version="1.0" encoding="UTF-8"?>${body}`, {
    status, headers: { "content-type": "application/xml", "x-amz-request-id": randomUUID() },
  });
  const error = (status, code) => xml(`<Error><Code>${code}</Code></Error>`, status);
  const escapeXml = (k) => k.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
  async function handle(request) {
    const url = new URL(request.url);
    if (url.origin !== origin) return error(502, "UnexpectedOrigin");
    const auth = request.headers.get("authorization") ?? "";
    const granted = scopes.filter((s) => auth.startsWith(`AWS4-HMAC-SHA256 Credential=${s.accessKeyId}/`));
    if (!granted.length) return error(403, "InvalidAccessKeyId");
    const [, bucket, ...rest] = url.pathname.split("/");
    const key = rest.map(decodeURIComponent).join("/");
    const q = url.searchParams;
    const multipart = q.has("uploads") || q.has("uploadId");
    const op = `${request.method} ${key ? "object" : "bucket"}${q.has("uploads") ? " uploads" : ""}${q.has("uploadId") ? " part" : ""}`;
    counts[op] = (counts[op] ?? 0) + 1;
    const allowed = (s, path) => s.bucket === bucket && path.startsWith(s.prefix) && (!multipart || s.multipart);
    const encodeKey = (k) => (q.get("encoding-type") === "url" ? encodeURIComponent(k).replaceAll("%2F", "/") : escapeXml(k));
    if (!key) {
      const prefix = q.get("prefix") ?? "";
      if (!granted.some((s) => allowed(s, prefix))) return error(403, "AccessDenied");
      if (q.has("uploads")) {
        const listed = [...uploads.values()].filter((u) => u.bucket === bucket && u.key.startsWith(prefix));
        return xml(`<ListMultipartUploadsResult><IsTruncated>false</IsTruncated>${listed.map((u) =>
          `<Upload><Key>${encodeKey(u.key)}</Key><UploadId>${u.id}</UploadId><Initiated>${u.initiated}</Initiated></Upload>`).join("")}</ListMultipartUploadsResult>`);
      }
      const keys = [...objects.keys()].filter((k) => k.startsWith(bucket + "/" + prefix)).sort()
        .map((k) => k.slice(bucket.length + 1));
      const after = q.get("continuation-token") ?? "";
      const page = keys.filter((k) => k > after).slice(0, Number(q.get("max-keys") ?? 1000));
      const truncated = page.length && page.at(-1) !== keys.at(-1);
      return xml(`<ListBucketResult><IsTruncated>${truncated}</IsTruncated>${truncated ? `<NextContinuationToken>${page.at(-1)}</NextContinuationToken>` : ""}${page.map((k) =>
        `<Contents><Key>${encodeKey(k)}</Key><LastModified>${objects.get(bucket + "/" + k).modified}</LastModified><ETag>"x"</ETag><Size>${objects.get(bucket + "/" + k).body.length}</Size></Contents>`).join("")}</ListBucketResult>`);
    }
    if (!granted.some((s) => allowed(s, key) && key !== s.prefix)) return error(403, "AccessDenied");
    const id = bucket + "/" + key;
    const uploadId = q.get("uploadId");
    if (request.method === "POST" && q.has("uploads")) {
      const upload = { id: randomUUID(), bucket, key, parts: new Map(), initiated: new Date().toISOString() };
      uploads.set(upload.id, upload);
      return xml(`<InitiateMultipartUploadResult><UploadId>${upload.id}</UploadId></InitiateMultipartUploadResult>`);
    }
    if (uploadId) {
      const upload = uploads.get(uploadId);
      if (!upload || upload.key !== key) return error(404, "NoSuchUpload");
      if (request.method === "PUT") {
        const body = Buffer.from(await request.arrayBuffer());
        const etag = `"${sha256(body)}"`;
        upload.parts.set(Number(q.get("partNumber")), { body, etag });
        return new Response(null, { headers: { etag } });
      }
      uploads.delete(uploadId);
      if (request.method === "DELETE") return new Response(null, { status: 204 });
      const body = Buffer.concat([...upload.parts.entries()].sort(([a], [b]) => a - b).map(([, p]) => p.body));
      objects.set(id, { body, modified: new Date().toISOString() });
      return xml(`<CompleteMultipartUploadResult><ETag>"${sha256(body)}"</ETag></CompleteMultipartUploadResult>`);
    }
    if (request.method === "PUT") {
      objects.set(id, { body: Buffer.from(await request.arrayBuffer()), modified: new Date().toISOString() });
      return new Response(null, { headers: { etag: '"x"' } });
    }
    if (request.method === "DELETE") {
      objects.delete(id);
      return new Response(null, { status: 204 });
    }
    const object = objects.get(id);
    if (!object) return error(404, "NoSuchKey");
    return new Response(request.method === "HEAD" ? null : object.body, { headers: { "content-length": String(object.body.length) } });
  }
  const debug = process.env.PURGE_PROOF_DEBUG === "1";
  return {
    async fetch(input, init) {
      // Miniflare calls outbound services with its own Request and the Miniflare instance.
      const request = typeof input === "object" && "url" in input ? input : new Request(input, init);
      const response = await handle(request);
      if (debug) console.error(`[kofra] ${request.method} ${new URL(request.url).pathname}${new URL(request.url).search} -> ${response.status}`);
      return response;
    },
    counts,
  };
}
