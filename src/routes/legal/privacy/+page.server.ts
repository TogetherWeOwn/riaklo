import { legalDocument } from '#lib/server/legal/index.ts';
import type { PageServerLoad } from './$types';

export const load: PageServerLoad = async ({ url, parent, locals }) =>
  legalDocument('privacy', url, (await parent()).appName, locals.env.LEGAL_PREVIEW, locals.env.PRIVACY_EFFECTIVE_DATE,
    locals.env.LEGAL_DRAFT);
