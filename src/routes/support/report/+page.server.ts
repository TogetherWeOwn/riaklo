import { error, fail, redirect } from '@sveltejs/kit';
import { boundedBody, intakeReady, parseReport } from '#lib/server/support.ts';
import { classifySupportReport } from '#lib/server/support-triage.ts';
import { withinRateLimit } from '#lib/edge-security.js';
import type { Actions, PageServerLoad } from './$types';

type ParsedReport = NonNullable<ReturnType<typeof parseReport>>;
type ReportFailure = {
  message: string;
  values?: ParsedReport['values'];
  errors?: ParsedReport['errors'];
};

export const load: PageServerLoad = ({ locals }) => ({ enabled: intakeReady(locals.env) });

export const actions = {
  default: async ({ request, url, locals }) => {
    if (!intakeReady(locals.env)) error(404, 'Support reports are currently closed.');
    if (request.headers.get('origin') !== url.origin) error(403, 'Submit this form from the support page.');
    if (request.headers.get('content-type')?.split(';')[0] !== 'application/x-www-form-urlencoded') {
      error(415, 'Use the support report form.');
    }

    let parsed: ReturnType<typeof parseReport> = null;
    try {
      const allowed = await withinRateLimit(locals.env.SUPPORT_RATE_LIMIT, request, 'support');
      // Read only the bounded form body so rejected submissions can return the user's draft.
      const body = await boundedBody(request);
      parsed = body === null ? null : parseReport(new URLSearchParams(body));
      if (!allowed) {
        return fail<ReportFailure>(429, { message: 'Too many reports. Try again in a minute.', values: parsed?.values });
      }
      if (!parsed) {
        return fail<ReportFailure>(400, { message: 'Use the support form to submit the four fields.' });
      }
      const { values, errors, report } = parsed;
      if (!report) return fail<ReportFailure>(400, { message: 'Correct the following fields and try again.', values, errors });
      const db = locals.env.SUPPORT_DB!;
      const fields = [crypto.randomUUID(), report.replyAddress, report.requestId, report.incidentTime, report.description];
      if (locals.env.SUPPORT_TRIAGE_ENABLED === 'true') {
        const triage = await classifySupportReport(report.description, locals.env.SUPPORT_AI);
        await db.prepare(`INSERT INTO support_cases
          (id, reply_address, request_id, incident_time, description,
           triage_category, triage_urgency, triage_app, triage_source)
          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`)
          .bind(...fields, triage.category, triage.urgency, triage.app, triage.source)
          .run();
        return { acknowledgement: { requestId: report.requestId } };
      }
      await db.prepare(`INSERT INTO support_cases
        (id, reply_address, request_id, incident_time, description) VALUES (?, ?, ?, ?, ?)`)
        .bind(...fields)
        .run();
    } catch {
      return fail<ReportFailure>(503, { message: 'We could not save your report. Try again.', values: parsed?.values });
    }
    redirect(303, '/support/report/received');
  }
} satisfies Actions;
