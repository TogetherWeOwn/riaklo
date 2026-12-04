import { error, fail } from '@sveltejs/kit';
import { appName } from '$lib/server/app-name';
import { isLegalPreview, legalDocument } from '$lib/server/legal';
import { acceptTerms, versionOfTerms } from '$lib/server/legal/acceptance';
import type { Actions, PageServerLoad } from './$types';

async function version(url: URL, appName: string) {
  return versionOfTerms(legalDocument('terms', url, appName).html);
}

export const load: PageServerLoad = async ({ url, parent }) => ({
  termsVersion: isLegalPreview(url) ? await version(url, (await parent()).appName) : null
});

export const actions: Actions = {
  default: async ({ request, url, platform }) => {
    if (!isLegalPreview(url)) error(404, 'Sign-up is unavailable');
    const termsVersion = await version(url, appName(platform));
    const acceptance = acceptTerms(await request.formData(), termsVersion);
    if (!acceptance) return fail(400, { message: 'Review and accept the current Terms of Service to continue.' });

    return { acceptance };
  }
};
