import { accountSuitePage } from '$lib/server/account-suite';
import type { PageServerLoad } from './$types';

export const load: PageServerLoad = (event) => ({ launcher: accountSuitePage(event).suite.launcher });
