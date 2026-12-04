import { DurableObject } from "cloudflare:workers";

const logoutEvent = "http://schemas.openid.net/event/backchannel-logout";

function decode(value) {
  return Uint8Array.from(atob(value.replaceAll("-", "+").replaceAll("_", "/")), (byte) => byte.charCodeAt(0));
}

async function verify(token, env, type) {
  if (typeof token !== "string" || token.length > 4096) return null;
  try {
    const [header, payload, signature] = token.split(".");
    const text = new TextDecoder();
    const { alg, kid, typ } = JSON.parse(text.decode(decode(header)));
    if (alg !== "ES256" || typ !== type) return null;
    const { keys } = await (await env.ACCOUNT.fetch(`${env.ISSUER}/jwks.json`)).json();
    const jwk = keys.find((key) => key.kid === kid);
    const key = await crypto.subtle.importKey("jwk", jwk, { name: "ECDSA", namedCurve: "P-256" }, false, ["verify"]);
    if (!await crypto.subtle.verify({ name: "ECDSA", hash: "SHA-256" }, key, decode(signature),
      new TextEncoder().encode(`${header}.${payload}`))) return null;
    const claims = JSON.parse(text.decode(decode(payload)));
    const now = Math.floor(Date.now() / 1000);
    if (claims.iss !== env.ISSUER || claims.aud !== "mail" || claims.exp <= now || claims.iat > now ||
      !/^[a-f0-9]{32}$/.test(claims.sid) || !/^[\w-]{43}$/.test(claims.sub)) return null;
    return claims;
  } catch {
    return null;
  }
}

// Test-only Worker. The durable state lets the proof exercise cached app sessions
// across separate Workers.dev requests and observe invalidation before a recheck.
export class MailSessionFixture extends DurableObject {
  async open(profile) {
    return this.ctx.storage.transaction(async (state) => {
      if (await state.get("logout")) return false;
      await state.put("profile", profile);
      return true;
    });
  }

  async read() {
    return (await this.ctx.storage.get("profile")) ?? null;
  }

  async pause(paused) {
    await this.ctx.storage.put("paused", paused);
  }

  async logout(claims) {
    return this.ctx.storage.transaction(async (state) => {
      const profile = await state.get("profile");
      if (profile && profile.sub !== claims.sub) return 400;
      if (await state.get("paused")) {
        await state.put("failed", claims.jti);
        return 503;
      }
      await state.delete("profile");
      await state.put("logout", claims);
      return 204;
    });
  }

  async receipt() {
    return (await this.ctx.storage.get("logout")) ?? null;
  }

  async failed() {
    return (await this.ctx.storage.get("failed")) ?? null;
  }
}

async function handle(request, env) {
  const { pathname, searchParams } = new URL(request.url);
  const session = (sid) => env.SESSIONS.getByName(sid);
  if (pathname === "/oidc/backchannel-logout" && request.method === "POST") {
    const claims = await verify((await request.formData()).get("logout_token"), env, "logout+jwt");
    if (!claims || !Object.hasOwn(claims.events ?? {}, logoutEvent) || !claims.jti || "nonce" in claims) {
      return new Response(null, { status: 400 });
    }
    return new Response(null, { status: await session(claims.sid).logout(claims) });
  }
  if (request.headers.get("Authorization") !== `Bearer ${env.TEST_KEY}`) {
    return new Response(null, { status: 404 });
  }
  const sid = searchParams.get("sid");
  switch (pathname) {
    case "/open": {
      const claims = await verify(await request.text(), env, "JWT");
      if (!claims || claims.nonce !== "mail-proof") return new Response(null, { status: 400 });
      const profile = await env.ACCOUNT.checkMailSession(claims.sid, claims.sub);
      return new Response(null, { status: profile && await session(claims.sid).open(profile) ? 204 : 401 });
    }
    case "/check":
      return Response.json(await env.ACCOUNT.checkMailSession(sid, searchParams.get("sub")));
    case "/update": {
      const { key, sub, email, version } = await request.json();
      return Response.json(await env.ACCOUNT.recordVerifiedEmail(key, sub, email, version));
    }
    case "/recheck": {
      const profile = await session(sid).read();
      const current = profile && await env.ACCOUNT.checkMailSession(sid, profile.sub);
      return Response.json(current && await session(sid).open(current) ? current : null);
    }
    case "/cached":
      return Response.json(await session(sid).read());
    case "/receipt":
      return Response.json(await session(sid).receipt());
    case "/failed":
      return Response.json(await session(sid).failed());
    case "/pause":
      await session(sid).pause(searchParams.get("paused") === "true");
      return new Response(null, { status: 204 });
    default:
      return new Response(null, { status: 404 });
  }
}

export default {
  async fetch(request, env) {
    const response = await handle(request, env);
    response.headers.set("Cache-Control", "no-store");
    response.headers.set("X-Request-ID", crypto.randomUUID());
    return response;
  },
};
