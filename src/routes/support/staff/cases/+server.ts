import { json } from '@sveltejs/kit';
import { boundedBody, staffActor, supportOperation } from '#lib/server/support.ts';
import type { RequestHandler } from './$types';

export const POST: RequestHandler = async ({ request, url, locals }) => {
  const reject = (status: number, message: string) => json({
    message, requestId: request.headers.get('x-request-id')
  }, { status });
  const db = locals.env.SUPPORT_DB;
  const actor = db && await staffActor(request, locals.env);
  if (!actor) return reject(404, 'Not found.');
  const origin = request.headers.get('origin');
  if (origin && origin !== url.origin) return reject(403, 'Request denied.');
  if (request.headers.get('content-type')?.split(';')[0] !== 'application/json') {
    return reject(415, 'Expected JSON.');
  }
  const body = await boundedBody(request);
  let input;
  try {
    input = body === null ? null : JSON.parse(body);
  } catch {
    return reject(400, 'Invalid operation.');
  }
  try {
    const result = await supportOperation(db!, actor, input, locals.env.SUPPORT_TRIAGE_ENABLED === 'true');
    if (!result) return reject(400, 'Invalid operation.');
    const exporting = input.operation === 'export';
    const headers: Record<string, string> = exporting
      ? { 'content-disposition': 'attachment; filename="support-report.json"' } : {};
    return json(result, { headers });
  } catch {
    return reject(503, 'Support records are temporarily unavailable.');
  }
};
