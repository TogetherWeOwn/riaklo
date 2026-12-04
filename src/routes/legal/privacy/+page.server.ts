import { legalDocument } from '$lib/server/legal';
import type { PageServerLoad } from './$types';

export const load: PageServerLoad = async ({ url, parent, platform }) =>
  legalDocument('privacy', url, (await parent()).appName, platform?.env.LEGAL_PREVIEW);
