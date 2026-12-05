const headerDefaults = {
  'strict-transport-security': 'max-age=31536000',
  'x-frame-options': 'DENY',
  'x-content-type-options': 'nosniff',
  'permissions-policy': 'camera=(), geolocation=(), microphone=()',
  'referrer-policy': 'same-origin'
};

const lockedPolicy = "default-src 'none'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'none'";
const scriptSources = ['strict-dynamic', 'report-sample', 'self', 'https://static.cloudflareinsights.com'];
const rumConnections = ['self', 'https://cloudflareinsights.com'];
/** @param {string} source */
const sourceExpression = (source) => source.startsWith('https:') ? source : `'${source}'`;

// SvelteKit gives its bootstrap script and SSR styles the same per-response nonce.
export const documentCsp = {
  mode: 'nonce',
  directives: {
    'default-src': ['none'],
    'base-uri': ['none'],
    'object-src': ['none'],
    'frame-ancestors': ['none'],
    'form-action': ['self'],
    'script-src': scriptSources,
    'style-src': ['self'],
    // Whitelist the app template's style="display: contents" wrapper.
    'style-src-attr': ['unsafe-hashes', 'sha256-tcbDxjMo+xKqM21aCGYbs/QAJqB7yUXC06oPWDapBgc='],
    'connect-src': rumConnections,
    'img-src': ['self'],
    'font-src': ['self']
  }
};

/**
 * Apply the suite policy to a response with mutable headers. Document renderers
 * can use the returned nonce for the trusted analytics script they insert.
 * @param {Headers} headers
 * @param {readonly string[]} [formRedirectOrigins]
 * @returns {string | undefined}
 */
export function secureResponse(headers, formRedirectOrigins = []) {
  for (const [name, value] of Object.entries(headerDefaults)) {
    if (name !== 'referrer-policy' || !headers.has(name)) headers.set(name, value);
  }

  const csp = headers.get('content-security-policy');
  if (!headers.get('content-type')?.toLowerCase().startsWith('text/html')) {
    // Download responses keep their sandbox directive.
    headers.set('content-security-policy', csp ? `${csp}, ${lockedPolicy}` : lockedPolicy);
    return;
  }

  const directives = new Map((csp ?? lockedPolicy).split(';').map((part) => {
    const [name, ...values] = part.trim().split(/\s+/);
    return [name, values];
  }));
  directives.delete('');
  const nonce = directives.get('script-src')?.join(' ').match(/'nonce-([A-Za-z0-9+/_=-]+)'/)?.[1]
    ?? btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(16))));
  directives.set('script-src', [`'nonce-${nonce}'`, ...scriptSources.map(sourceExpression)]);
  directives.set('connect-src', rumConnections.map(sourceExpression));
  directives.set('frame-ancestors', ["'none'"]);
  const forms = directives.get('form-action');
  if (forms?.includes("'self'")) {
    for (const candidate of formRedirectOrigins) {
      if (URL.canParse(candidate)) {
        const origin = new URL(candidate);
        if (origin.protocol === 'https:' && origin.origin === candidate) forms.push(origin.origin);
      }
    }
  }
  headers.set('content-security-policy', [...directives].map(([name, sources]) => [name, ...sources].join(' ')).join('; '));
  headers.set('cache-control', 'private, no-store');
  headers.delete('etag');
  return nonce;
}

/**
 * Cloudflare supplies the ingress address. A missing address shares one bucket,
 * so a caller without one still has a quota. Missing or failed bindings reject.
 * @param {{limit: (options: {key: string}) => Promise<{success: boolean}>} | undefined} binding
 * @param {Request} request
 * @param {string} [scope]
 */
export async function withinRateLimit(binding, request, scope = 'form') {
  if (!binding) throw new Error('Rate limiter unavailable');
  const host = new URL(request.url).hostname;
  const address = request.headers.get('cf-connecting-ip')?.trim() || 'unknown';
  return (await binding.limit({ key: `${host}:${scope}:${address}` })).success;
}
