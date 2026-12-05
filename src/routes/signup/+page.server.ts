import { error, fail } from '@sveltejs/kit';
import { appName } from '#lib/server/app-name.ts';
import { legalDocument } from '#lib/server/legal/index.ts';
import { acceptTerms, versionOfTerms } from '#lib/server/legal/acceptance.ts';
import { isLegalPreview } from '#lib/server/legal/render.ts';
import type { Actions, PageServerLoad } from './$types';

async function version(url: URL, appName: string, previewBinding?: string) {
  return versionOfTerms(legalDocument('terms', url, appName, previewBinding).html);
}

export const load: PageServerLoad = async ({ url, parent, locals }) => {
  const previewBinding = locals.env.LEGAL_PREVIEW;
  return {
    termsVersion: isLegalPreview(url, previewBinding)
      ? await version(url, (await parent()).appName, previewBinding)
      : null
  };
};

export const actions: Actions = {
  default: async ({ request, url, locals }) => {
    const previewBinding = locals.env.LEGAL_PREVIEW;
    if (!isLegalPreview(url, previewBinding)) error(404, 'Sign-up is unavailable');
    const termsVersion = await version(url, appName(locals.env), previewBinding);
    const acceptance = acceptTerms(await request.formData(), termsVersion);
    if (!acceptance) return fail(400, { message: 'Review and accept the current Terms of Service to continue.' });

    return { acceptance };
  }
};
