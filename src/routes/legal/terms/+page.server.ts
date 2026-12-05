import { error } from '@sveltejs/kit';
import { legalDocument, termsRevision } from '#lib/server/legal/index.ts';
import type { PageServerLoad } from './$types';

export const load: PageServerLoad = async ({ url, parent, locals }) => {
  const { appName } = await parent();
  const document = legalDocument('terms', url, appName, locals.env.LEGAL_PREVIEW, undefined, locals.env.LEGAL_DRAFT);
  const version = url.searchParams.get('version');
  if (version !== null && version !== await termsRevision(appName, document.preview)) {
    error(409, 'These Terms have changed. Reopen your sign-in link to review the current version.');
  }
  return document;
};
