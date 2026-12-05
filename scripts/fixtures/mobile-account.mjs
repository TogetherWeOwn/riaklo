const suite = {
  entitlements: {
    active_plans: ['drive'],
    included_storage_bytes: 5000000000
  },
  launcher: [{ app: 'drive', href: 'https://files.example.test/' }],
  exports: [],
  storage: null
};

const views = new Map([
  ['/account/apps', { suite }],
  ['/account/plan', { suite, plans: [], close_account: true, closing: false }],
  ['/account/sessions', {
    csrf_token: 'fixture',
    sessions: [{ id: 'fixture', device: 'Mobile browser', current: true, created_at: 1700000000, last_seen_at: 1700003600 }]
  }]
]);

// This test-only Worker has no account database. Every rendered view is synthetic.
export default {
  async fetch(request, env) {
    const view = views.get(new URL(request.url).pathname);
    if (!view || request.method !== 'GET') return new Response(null, { status: 404 });

    const response = await env.SHELL.fetch(new Request(request.url, {
      method: 'POST',
      body: JSON.stringify({ view, appName: env.APP_NAME, rumToken: env.CF_WEB_ANALYTICS_TOKEN })
    }));
    const result = new Response(response.body, response);
    result.headers.set('x-app-revision', env.GIT_SHA);
    return result;
  }
};
