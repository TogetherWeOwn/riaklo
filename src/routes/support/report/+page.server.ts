import { error, fail, redirect } from '@sveltejs/kit';
import { boundedBody, intakeReady, parseReport } from '#lib/server/support.ts';
import { withinRateLimit } from '#lib/edge-security.js';
import type { Actions, PageServerLoad } from './$types';

export const load: PageServerLoad = ({ locals }) => ({ enabled: intakeReady(locals.env) });

export const actions: Actions = {
  default: async ({ request, url, locals }) => {
    if (!intakeReady(locals.env)) error(404, 'Support reports are currently closed.');
    if (request.headers.get('origin') !== url.origin) error(403, 'Submit this form from the support page.');
    if (request.headers.get('content-type')?.split(';')[0] !== 'application/x-www-form-urlencoded') {
      error(415, 'Use the support report form.');
    }

    try {
      if (!await withinRateLimit(locals.env.SUPPORT_RATE_LIMIT, request, 'support')) {
        return fail(429, { message: 'Too many reports. Try again in a minute.' });
      }
      const body = await boundedBody(request);
      const report = body === null ? null : parseReport(new URLSearchParams(body));
      if (!report) {
        return fail(400, { message: 'Check the reply address, request ID, UTC time, and description.' });
      }
      await locals.env.SUPPORT_DB!.prepare(`INSERT INTO support_cases
        (id, reply_address, request_id, incident_time, description) VALUES (?, ?, ?, ?, ?)`)
        .bind(crypto.randomUUID(), report.replyAddress, report.requestId, report.incidentTime, report.description)
        .run();
    } catch {
      return fail(503, { message: 'We could not save your report. Try again.' });
    }
    redirect(303, '/support/report/received');
  }
};
