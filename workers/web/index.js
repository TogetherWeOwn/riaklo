import { WorkerEntrypoint, withEnv } from 'cloudflare:workers';
import app from '../../.svelte-kit/cloudflare/worker/index.js';
import errorPage from '../../src/error.html';
import { cleanSupportUrl } from '../../src/lib/support-navigation.js';
import { secureResponse } from '../../src/lib/edge-security.js';
import { maintainSupport } from './support/lifecycle.js';

function isHtml(value) {
  return value?.toLowerCase().startsWith('text/html');
}

function removeBodyHeaders(headers) {
  for (const header of ['content-disposition', 'content-encoding', 'content-length', 'content-range', 'etag']) {
    headers.delete(header);
  }
}

function decorateHtml(response, token, requestId) {
  const nonce = secureResponse(response.headers);
  if (!response.body || !isHtml(response.headers.get('content-type'))) {
    return response;
  }
  response.headers.delete('content-length');
  let hasReference = false;
  const rewriter = new HTMLRewriter()
    .on('[data-request-id]', {
      element(element) {
        hasReference = true;
        element.setInnerContent(requestId);
      }
    })
    .on('head', {
      element(element) {
        element.append(`<meta name="request-id" content="${requestId}">`, { html: true });
      }
    });
  if (response.status >= 400) {
    rewriter.on('body', {
      element(element) {
        element.onEndTag((tag) => {
          if (!hasReference) tag.before(`<p>Request ID <code data-request-id>${requestId}</code></p>`, { html: true });
        });
      }
    });
  }
  if (/^[a-f0-9]{32}$/i.test(token ?? '')) {
    const beacon = `<script nonce="${nonce}" defer fetchpriority="low" src="https://static.cloudflareinsights.com/beacon.min.js" data-cf-beacon='{"token":"${token}"}'></script>`;
    rewriter.on('body', {
      element(element) {
        element.append(beacon, { html: true });
      }
    });
  }
  return rewriter.transform(response);
}

async function errorResponse(response, request, requestId) {
  const type = response.headers.get('content-type')?.split(';')[0];
  const accept = request.headers.get('accept') ?? '';
  if (isHtml(type)) return response;
  const headers = new Headers(response.headers);
  const init = { status: response.status, headers };
  if (accept.includes('text/html')) {
    await response.body?.cancel();
    removeBodyHeaders(headers);
    headers.set('content-type', 'text/html; charset=utf-8');
    return new Response(errorPage, init);
  }
  const isJson = type === 'application/json' || type?.endsWith('+json');
  const isText = type === 'text/plain' || !type;
  const wantsJson = accept.includes('application/json');
  if (!isJson && !isText && !wantsJson) return response;

  removeBodyHeaders(headers);
  if (isJson) {
    const body = await response.json().catch(() => ({ message: 'Request failed' }));
    const fields = body && typeof body === 'object' && !Array.isArray(body) ? body : { error: body };
    return Response.json({ ...fields, requestId }, init);
  }
  if (!isText) await response.body?.cancel();
  const message = (isText && await response.text()) || 'Request failed';
  if (wantsJson) {
    headers.delete('content-type');
    return Response.json({ message, requestId }, init);
  }
  return new Response(`${message}\nRequest ID ${requestId}`, init);
}

// Only the account Worker's named service binding reaches this entry point.
export class SessionPage extends WorkerEntrypoint {
  async fetch(request) {
    let id = crypto.randomUUID().replaceAll('-', '');
    const fail = (status, message) => Response.json({ message, requestId: id }, {
      status, headers: { 'x-request-id': id, 'cache-control': 'no-store' }
    });
    const path = new URL(request.url).pathname;
    const binding = path === '/account/sessions'
      ? 'MEMBER_SESSIONS'
      : ['/account/apps', '/account/plan'].includes(path) && 'MEMBER_SUITE';
    if (request.method !== 'POST' || !binding) {
      return fail(404, 'Page not found');
    }
    try {
      const { view, appName, rumToken, requestId } = await request.json();
      if (typeof requestId === 'string' && /^[a-f0-9]{32}$/i.test(requestId)) id = requestId;
      // The adapter reads the imported environment during SSR. Keep the view scoped to this RPC.
      const env = { ...this.env, [binding]: view, APP_NAME: appName };
      const response = await withEnv(env, () => app.fetch(new Request(request.url), env));
      if (response.status === 200) {
        const result = new Response(response.body, response);
        result.headers.set('x-request-id', id);
        return decorateHtml(result, rumToken, id);
      }
      await response.body?.cancel();
    } catch {
      // Report only the reference. The render input contains member data.
    }
    return fail(503, 'Page unavailable');
  }
}

export class RequestLog extends WorkerEntrypoint {
  write(requestId, status) {
    if (!/^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/.test(requestId)) return;
    if (!Number.isInteger(status) || status < 400 || status > 599) return;
    console.warn('Web request returned an error', { requestId, status });
  }
}

export default {
  async fetch(request, env, ctx) {
    const requestId = crypto.randomUUID();
    const cleanup = cleanSupportUrl(request, requestId);
    if (cleanup) {
      secureResponse(cleanup.headers);
      return cleanup;
    }
    const url = new URL(request.url);
    const headers = new Headers(request.headers);
    headers.set('x-request-id', requestId);
    let response;
    try {
      response = await app.fetch(new Request(request, { headers }), env);
    } catch {
      response = new Response('Request failed', { status: 500 });
    }

    const failed = response.status >= 400;
    if (failed && request.method !== 'HEAD') response = await errorResponse(response, request, requestId);

    const result = new Response(response.body, response);
    result.headers.set('x-request-id', requestId);
    if (env.GIT_SHA) result.headers.set('x-app-revision', env.GIT_SHA);
    if (url.pathname.startsWith('/support/')) {
      result.headers.set('cache-control', 'no-store');
      result.headers.set('referrer-policy', 'same-origin');
      result.headers.set('x-robots-tag', 'noindex, nofollow');
    }
    // Production stays out of search results until the public launch gate opens.
    if (env.NOINDEX === 'true') result.headers.set('x-robots-tag', 'noindex, nofollow');
    if (failed) {
      result.headers.set('cache-control', 'no-store');
      // The loopback invocation has no inbound request URL in its metadata.
      if (ctx.exports?.RequestLog) {
        ctx.waitUntil(ctx.exports.RequestLog.write(requestId, result.status).catch(() => {}));
      }
    }

    return decorateHtml(result, env.CF_WEB_ANALYTICS_TOKEN, requestId);
  },

  async scheduled(_event, env) {
    try {
      await maintainSupport(env);
    } catch {
      throw new Error('Support maintenance failed.');
    }
  }
};
