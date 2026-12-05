import { createRemoteJWKSet, jwtVerify } from 'jose';
import type { SupportAi } from './support-triage.ts';

export interface SupportEnv {
  SUPPORT_INTAKE_ENABLED?: string;
  SUPPORT_TRIAGE_ENABLED?: string;
  SUPPORT_AI?: SupportAi;
  SUPPORT_RATE_LIMIT?: RateLimit;
  SUPPORT_DB?: D1Database;
  SUPPORT_EMAIL_ROUTE?: SendEmail;
  SUPPORT_EMAIL_FROM?: string;
  SUPPORT_EMAIL?: string;
  SUPPORT_ACCESS_ISSUER?: string;
  SUPPORT_ACCESS_AUD?: string;
}

const requestIdPattern = /^(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$/i;
const caseIdPattern = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const emailPattern = /^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/i;

function isEmail(value: string) {
  return value.length <= 254 && emailPattern.test(value);
}

export function intakeReady(env: SupportEnv) {
  return env.SUPPORT_INTAKE_ENABLED === 'true'
    && Boolean(env.SUPPORT_DB && env.SUPPORT_EMAIL_ROUTE && env.SUPPORT_RATE_LIMIT)
    && isEmail(env.SUPPORT_EMAIL_FROM ?? '')
    && isEmail(env.SUPPORT_EMAIL ?? '');
}

export async function boundedBody(request: Request) {
  const reader = request.body?.getReader();
  if (!reader) return null;
  const bytes = new Uint8Array(8192);
  let length = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) return new TextDecoder().decode(bytes.subarray(0, length));
    if (value.length > bytes.length - length) {
      await reader.cancel();
      return null;
    }
    bytes.set(value, length);
    length += value.length;
  }
}

export function parseReport(form: URLSearchParams) {
  const keys = ['replyAddress', 'requestId', 'incidentTime', 'description'];
  if (form.size !== keys.length || keys.some((key) => form.getAll(key).length !== 1)) return null;

  const values = {
    replyAddress: form.get('replyAddress')!,
    requestId: form.get('requestId')!,
    incidentTime: form.get('incidentTime')!,
    description: form.get('description')!.replaceAll('\r\n', '\n')
  };
  const replyAddress = values.replyAddress.trim();
  const requestId = values.requestId.trim().toLowerCase();
  const time = values.incidentTime.trim();
  const description = values.description.trim();
  const date = new Date(`${time}:00Z`);
  const validTime = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(time)
    && Number.isFinite(date.valueOf()) && date.toISOString().slice(0, 16) === time;
  const errors = {
    replyAddress: isEmail(replyAddress) ? undefined : 'Enter a valid reply email address.',
    requestId: requestIdPattern.test(requestId) ? undefined : 'Enter the request ID shown with the error.',
    incidentTime: validTime ? undefined : 'Enter a valid date and time in UTC.',
    description: description && description.length <= 500 && !/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(description)
      ? undefined
      : 'Enter a description using 1 to 500 characters of plain text.'
  };
  if (Object.values(errors).some(Boolean)) return { values, errors };
  return { values, report: { replyAddress, requestId, incidentTime: date.toISOString(), description } };
}

let accessKeys: { issuer: string; jwks: ReturnType<typeof createRemoteJWKSet> } | undefined;

export async function staffActor(request: Request, env: SupportEnv) {
  const issuer = env.SUPPORT_ACCESS_ISSUER;
  const audience = env.SUPPORT_ACCESS_AUD;
  const token = request.headers.get('cf-access-jwt-assertion');
  if (!issuer || !/^https:\/\/[a-z\d-]+\.cloudflareaccess\.com$/.test(issuer) || !audience || !token) {
    return null;
  }
  try {
    if (accessKeys?.issuer !== issuer) {
      accessKeys = { issuer, jwks: createRemoteJWKSet(new URL('/cdn-cgi/access/certs', issuer)) };
    }
    const { payload } = await jwtVerify(token, accessKeys.jwks, {
      issuer, audience, algorithms: ['RS256'], requiredClaims: ['sub', 'exp', 'iat']
    });
    return typeof payload.email === 'string' && isEmail(payload.email) && payload.sub ? payload.sub : null;
  } catch {
    return null;
  }
}

const visible = "(purge_at IS NULL OR purge_at > datetime('now'))";
const fields = 'id, reply_address, request_id, incident_time, description, closed_at';
const triageFields = 'triage_category, triage_urgency, triage_app, triage_source';
const urgencyRank = "CASE triage_urgency WHEN 'high' THEN 0 WHEN 'normal' THEN 1 WHEN 'low' THEN 2 ELSE 1 END";
const pageSize = 100;

export async function supportOperation(db: D1Database, actor: string, value: unknown, triageEnabled: boolean) {
  if (!value || typeof value !== 'object' || !('operation' in value)) return null;
  const operation = value.operation;
  const selectedFields = triageEnabled ? `${fields}, ${triageFields}` : fields;
  if (operation === 'find') {
    if ('query' in value && typeof value.query !== 'string') return null;
    if ('after' in value && typeof value.after !== 'string') return null;
    const query = 'query' in value ? (value.query as string).toLowerCase() : '';
    const after = 'after' in value ? (value.after as string).toLowerCase() : '';
    const match = query === '' ? 'closed_at IS NULL'
      : isEmail(query) ? 'reply_address = ?'
      : caseIdPattern.test(query) ? '(id = ? OR request_id = ?)'
      : requestIdPattern.test(query) ? 'request_id = ?' : null;
    if (!match) return null;
    const queue = triageEnabled && query === '';
    const rankedCursor = queue && /^([0-2]):(.+)$/.exec(after);
    const cursorId = rankedCursor ? rankedCursor[2] : after;
    if (after && !caseIdPattern.test(cursorId)) return null;
    const args: (string | number)[] = caseIdPattern.test(query) ? [query, query] : query ? [query] : [];
    let order = 'id';
    let boundary = 'id > ?';
    if (queue) {
      order = `${urgencyRank}, id`;
      if (after && !rankedCursor) {
        // Existing staff tools pass a case ID. New cursors carry the rank even if the case is deleted.
        boundary = `(${order}) > (COALESCE((SELECT ${urgencyRank} FROM support_cases WHERE id = ?), 1), ?)`;
        args.push(cursorId);
      } else {
        boundary = `(${order}) > (?, ?)`;
        args.push(rankedCursor ? Number(rankedCursor[1]) : -1);
      }
    }
    args.push(cursorId);
    const where = `${match} AND ${boundary} AND ${visible} ORDER BY ${order} LIMIT ${pageSize}`;
    const [page] = await db.batch<{ id: string; triage_urgency?: string }>([
      db.prepare(`SELECT ${selectedFields} FROM support_cases WHERE ${where}`).bind(...args),
      db.prepare(`WITH matched AS (SELECT id FROM support_cases WHERE ${where})
        INSERT INTO support_access_log (actor, operation, case_id, result_count)
        SELECT ?, 'find', matched.id, matched.id IS NOT NULL FROM (SELECT 1)
        LEFT JOIN matched ON 1`).bind(...args, actor)
    ]);
    if (queue && page.results.length === pageSize) {
      const last = page.results[pageSize - 1];
      const rank = last.triage_urgency === 'high' ? 0 : last.triage_urgency === 'low' ? 2 : 1;
      return { reports: page.results, nextAfter: `${rank}:${last.id}` };
    }
    return { reports: page.results };
  }
  if (operation !== 'export' && operation !== 'close' && operation !== 'delete') return null;
  if (!('id' in value) || typeof value.id !== 'string') return null;
  const id = value.id.toLowerCase();
  if (!caseIdPattern.test(id)) return null;

  if (operation === 'export') {
    const [selected] = await db.batch([
      db.prepare(`SELECT ${selectedFields} FROM support_cases WHERE id = ? AND ${visible}`).bind(id),
      db.prepare(`INSERT INTO support_access_log (actor, operation, case_id, result_count)
        SELECT ?, 'export', ?, count(*) FROM support_cases WHERE id = ? AND ${visible}`)
        .bind(actor, id, id)
    ]);
    return { report: selected.results[0] ?? null };
  }

  const statement = operation === 'close'
    ? `UPDATE support_cases SET closed_at = datetime('now'), purge_at = datetime('now', '+3 years', 'floor')
        WHERE id = ? AND closed_at IS NULL`
    : 'DELETE FROM support_cases WHERE id = ?';
  const [changed] = await db.batch([
    db.prepare(statement).bind(id),
    db.prepare(`INSERT INTO support_access_log (actor, operation, case_id, result_count)
      VALUES (?, ?, ?, changes())`).bind(actor, operation, id)
  ]);
  return { changed: changed.meta.changes === 1 };
}
