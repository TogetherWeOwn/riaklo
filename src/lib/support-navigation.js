export const supportReportPath = '/support/report';

const supportPath = /^\/support(?:\/|$)/i;

/** @param {string} pathname */
function isSupportPath(pathname) {
  if (supportPath.test(pathname)) return true;
  if (!pathname.includes('%')) return false;

  // Decode for matching only. Reduce each completed escape in place so
  // nested encodings take linear work and malformed escapes stay literal.
  const decoded = [];
  for (const char of pathname) {
    decoded.push(char);
    while (decoded.at(-3) === '%') {
      const hex = decoded.slice(-2).join('');
      if (!/^[0-9a-f]{2}$/i.test(hex)) break;
      decoded.length -= 3;
      decoded.push(String.fromCharCode(Number.parseInt(hex, 16)));
    }
  }
  return supportPath.test(decoded.join(''));
}

/**
 * Legacy support links sometimes contain a diagnostic ID. Redact the query
 * at the Worker ingress (Wrangler), then redirect before emitting HTML/RUM.
 * @param {Request} request
 * @param {string} requestId
 */
export function cleanSupportUrl(request, requestId) {
  const url = new URL(request.url);
  url.hash = '';
  const original = url.href;
  url.search = '';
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
