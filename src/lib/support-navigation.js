export const supportReportPath = '/support/report';

/** @param {string} pathname */
function isSupportPath(pathname) {
  for (;;) {
    if (/^\/support(?:\/|$)/i.test(pathname)) return true;

    // Decode for matching only. Malformed escapes elsewhere in the path
    // must not prevent recognizing an encoded support segment.
    const decoded = pathname.replace(/%(?:25)*([0-9a-f]{2})/gi, (_, hex) =>
      String.fromCharCode(Number.parseInt(hex, 16))
    );
    if (decoded === pathname) return false;
    pathname = decoded;
  }
}

/**
 * Legacy support links sometimes contain a diagnostic ID. Redact the query
 * at the Worker ingress (Wrangler), then redirect before emitting HTML/RUM.
 * @param {Request} request
 * @param {string} requestId
 */
export function cleanSupportUrl(request, requestId) {
  const url = new URL(request.url);
  const original = url.href;
  url.search = '';
  url.hash = '';
  if (url.href === original || !isSupportPath(url.pathname)) return null;
  const headers = {
    'cache-control': 'no-store',
    'referrer-policy': 'no-referrer',
    'x-request-id': requestId
  };
  if (request.method === 'GET' || request.method === 'HEAD') {
    // An explicit empty fragment prevents the browser from inheriting the
    // original fragment, which is not sent to the Worker.
    return new Response(null, { status: 303, headers: { ...headers, location: `${url.pathname}#` } });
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
