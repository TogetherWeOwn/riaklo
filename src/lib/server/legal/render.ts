import { marked } from 'marked';

const placeholders = /\{[^{}\n]*\}|%7b[^%\n]*%7d|\[\[|\]\]/gi;
const email = /^[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+$/;

export function isLegalPreview(url: URL, binding: string | undefined) {
  if (binding === 'false') return false;
  return ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname) ||
    (binding === 'true' && url.hostname.endsWith('.workers.dev'));
}

// Closed beta: the production deployment serves the draft documents (synthetic
// configuration, banner on) until the public launch gate publishes the final
// ones. The release gate refuses draft mode once public sign-up is open.
export function isLegalDraft(binding: string | undefined) {
  return binding === 'true';
}

const fields = {
  APP_NAME: Boolean,
  LEGAL_EFFECTIVE_DATE: (value: string) => {
    const date = new Date(value);
    return /^\d{4}-\d{2}-\d{2}$/.test(value) &&
      Number.isFinite(date.valueOf()) && date.toISOString().slice(0, 10) === value;
  },
  PRIVACY_EMAIL: (value: string) => email.test(value),
  SUPPORT_EMAIL: (value: string) => email.test(value),
  ABUSE_EMAIL: (value: string) => email.test(value),
  KOFRA_MAIL_PRIVACY_URL: (value: string) => {
    const url = URL.parse(value);
    return url?.protocol === 'https:' && !url.username && !url.password;
  },
  EMAIL_PROVIDER: Boolean,
  EMAIL_PROVIDER_LOCATION: Boolean,
  DMCA_AGENT: Boolean
};

function escape(value: string) {
  return value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;').replaceAll("'", '&#39;');
}

export function renderLegal(source: string, config: Readonly<Record<string, unknown>>) {
  const values = new Map<string, string>();
  const invalid = [];
  for (const [field, valid] of Object.entries(fields)) {
    const raw = config[field];
    const value = typeof raw === 'string' ? raw.trim() : '';
    if (!value || !valid(value) || value.match(placeholders) || /^(tbd|todo|placeholder|open)$/i.test(value)) {
      invalid.push(field);
    } else {
      values.set(field, value);
    }
  }
  if (invalid.length) throw new Error(`Missing or invalid legal values: ${invalid.join(', ')}`);

  // The Markdown is checked into this repository. Escape all config substitutions
  // after parsing so they cannot introduce Markdown syntax or executable HTML.
  const html = marked.parse(source, {
    async: false,
    walkTokens(token) {
      if (token.type === 'html') throw new Error('Legal Markdown must not contain raw HTML');
      if (token.type === 'link' && token.href === '{KOFRA_MAIL_PRIVACY_URL}') {
        token.href = new URL(values.get('KOFRA_MAIL_PRIVACY_URL')!).href;
      }
    }
  }).replace(/\{([A-Z_]+)\}/g, (marker, field) => {
    const value = values.get(field);
    if (value === undefined) throw new Error(`Unknown legal placeholder: ${marker}`);
    return escape(value);
  });
  const remaining = html.match(placeholders);
  if (remaining) throw new Error(`Unresolved legal placeholder: ${remaining[0]}`);
  return html;
}
