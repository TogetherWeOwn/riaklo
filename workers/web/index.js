import { WorkerEntrypoint, withEnv } from 'cloudflare:workers';
import app from '../../.svelte-kit/cloudflare/worker/index.js';
import errorPage from '../../src/error.html';
import { cleanSupportUrl } from '../../src/lib/support-navigation.js';
import { secureResponse } from '../../src/lib/edge-security.js';
import { maintainSupport } from './support/lifecycle.js';

function isHtml(value) {
  return value?.toLowerCase().startsWith('text/html');
}

function fallback(status) {
  return new Response(errorPage, {
    status,
    headers: { 'content-type': 'text/html; charset=utf-8' }
  });
}

function decorateHtml(response, token, requestId) {
  const nonce = secureResponse(response.headers);
  if (!response.body || !isHtml(response.headers.get('content-type'))) {
    return response;
  }
  const rewriter = new HTMLRewriter()
    .on('[data-request-id]', {
      element(element) {
        element.setInnerContent(requestId);
      }
    })
    .on('head', {
      element(element) {
        element.append(`<meta name="request-id" content="${requestId}">`, { html: true });
      }
    });
  if (/^[a-f0-9]{32}$/i.test(token ?? '')) {
    const beacon = `<script nonce="${nonce}" defer src="https://static.cloudflareinsights.com/beacon.min.js" data-cf-beacon='{"token":"${token}"}'></script>`;
    rewriter.on('body', {
      element(element) {
        element.append(beacon, { html: true });
      }
    });
  }
  return rewriter.transform(response);
}

// Only the account Worker's named service binding reaches this entry point.
export class SessionPage extends WorkerEntrypoint {
  async fetch(request) {
    const path = new URL(request.url).pathname;
    const binding = path === '/account/sessions'
      ? 'MEMBER_SESSIONS'
      : ['/account/apps', '/account/plan'].includes(path) && 'MEMBER_SUITE';
    if (request.method !== 'POST' || !binding) {
      return new Response(null, { status: 404 });
    }
    const { view, appName, rumToken, requestId } = await request.json();
    // The adapter reads the imported environment during SSR. Keep the view scoped to this RPC.
    const env = { ...this.env, [binding]: view, APP_NAME: appName };
    const response = await withEnv(env, () => app.fetch(new Request(request.url), env));
    if (response.status !== 200) return new Response(null, { status: 503 });
    const id = typeof requestId === 'string' && /^[a-f0-9]{32}$/i.test(requestId) ? requestId : '';
    return decorateHtml(new Response(response.body, response), rumToken, id);
  }
}

export default {
  async fetch(request, env) {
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
      response = fallback(500);
    }

    const failed = response.status >= 400;
    if (
      failed &&
      !isHtml(response.headers.get('content-type')) &&
      request.headers.get('accept')?.includes('text/html')
    ) {
      await response.body?.cancel();
      response = fallback(response.status);
    }

    const result = new Response(response.body, response);
    result.headers.set('x-request-id', requestId);
    if (env.GIT_SHA) result.headers.set('x-app-revision', env.GIT_SHA);
    if (url.pathname.startsWith('/support/')) {
      result.headers.set('cache-control', 'no-store');
      result.headers.set('referrer-policy', 'same-origin');
      result.headers.set('x-robots-tag', 'noindex, nofollow');
    }
    if (failed) {
      result.headers.set('cache-control', 'no-store');
      console.warn('Web request returned an error', { requestId, status: result.status });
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
