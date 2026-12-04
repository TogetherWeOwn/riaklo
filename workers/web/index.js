import app from '../../.svelte-kit/cloudflare/_worker.js';
import errorPage from '../../src/error.html';

function isHtml(value) {
  return value?.startsWith('text/html');
}

function fallback(status) {
  return new Response(errorPage, {
    status,
    headers: { 'content-type': 'text/html; charset=utf-8' }
  });
}

export default {
  async fetch(request, env, ctx) {
    const requestId = crypto.randomUUID();
    let response;
    try {
      response = await app.fetch(request, env, ctx);
    } catch (error) {
      console.error('Web Worker request failed', { requestId, error });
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
    if (failed) {
      result.headers.set('cache-control', 'no-store');
      console.warn('Web request returned an error', { requestId, status: result.status });
    }

    if (!result.body || !isHtml(result.headers.get('content-type'))) {
      return result;
    }

    result.headers.delete('etag');
    const rewriter = new HTMLRewriter().on('[data-request-id]', {
      element(element) {
        element.setInnerContent(requestId);
      }
    });

    const token = env.CF_WEB_ANALYTICS_TOKEN;
    if (/^[a-f0-9]{32}$/i.test(token ?? '')) {
      const beacon = `<script defer src="https://static.cloudflareinsights.com/beacon.min.js" data-cf-beacon='{"token":"${token}"}'></script>`;
      rewriter.on('body', {
        element(element) {
          element.append(beacon, { html: true });
        }
      });
    }

    return rewriter.transform(result);
  }
};
