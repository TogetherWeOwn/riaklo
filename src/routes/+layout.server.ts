import { appName } from '$lib/server/app-name';
import type { LayoutServerLoad } from './$types';

export const load: LayoutServerLoad = ({ platform }) => ({
  appName: appName(platform),
  memberSessionsPage: platform?.env.MEMBER_SESSIONS !== undefined,
  pricingEnabled: platform?.env.PRICING_PAGE_ENABLED === 'true'
});
