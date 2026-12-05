import { appName } from '#lib/server/app-name.ts';
import type { LayoutServerLoad } from './$types';

export const load: LayoutServerLoad = ({ locals }) => ({
  appName: appName(locals.env),
  memberSessionsPage: locals.env.MEMBER_SESSIONS !== undefined,
  pricingEnabled: locals.env.PRICING_PAGE_ENABLED === 'true'
});
