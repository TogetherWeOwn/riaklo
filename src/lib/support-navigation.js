export const supportReportPath = '/support/report';

/**
 * Legacy support links sometimes contain a diagnostic ID. Redact the query
 * at the Worker ingress (Wrangler), then redirect before emitting HTML/RUM.
 * @param {Request} request
 * @param {string} requestId
 */
export function cleanSupportUrl(request, requestId) {
  const url = new URL(request.url);
  if (!url.pathname.startsWith('/support/') || !url.search) return null;
  const headers = {
    'cache-control': 'no-store',
    'referrer-policy': 'no-referrer',
    'x-request-id': requestId
  };
  if (request.method === 'GET' || request.method === 'HEAD') {
    return new Response(null, { status: 303, headers: { ...headers, location: url.pathname } });
  }
  return new Response(`Use the support page URL.\nRequest ID ${requestId}`, { status: 400, headers });
}

/**
 * @param {string | undefined} flag
 * @param {string | undefined} origin
 */
export function supportIntakeHref(flag, origin) {
  if (flag !== 'true' || !origin) return null;
  try {
    const url = new URL(origin);
    if (url.protocol === 'https:' && url.origin === origin) {
      return new URL(supportReportPath, url).href;
    }
  } catch {
    // Missing or malformed configuration leaves the intake link closed.
  }
  return null;
}
