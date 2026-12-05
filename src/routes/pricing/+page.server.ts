import { error } from '@sveltejs/kit';
import { pricingCatalog } from '#lib/server/pricing-catalog.ts';
import type { PageServerLoad } from './$types';

export const load: PageServerLoad = async ({ parent, locals, setHeaders }) => {
  const { pricingEnabled } = await parent();
  if (!pricingEnabled) error(404, 'Page not found');
  setHeaders({ 'cache-control': 'no-store' });

  const { ACCOUNT_SIGNUP_URL, BILLING_CATALOG, PAID_BILLING_ENABLED } = locals.env;
  try {
    const pricing = pricingCatalog(BILLING_CATALOG, PAID_BILLING_ENABLED);
    if (!ACCOUNT_SIGNUP_URL) {
      if (pricing) throw new Error('Missing sign-up URL');
      return { pricing, signupUrl: null };
    }
    const signup = new URL(ACCOUNT_SIGNUP_URL);
    if (signup.protocol !== 'https:' || signup.username || signup.password) {
      throw new Error('Invalid sign-up URL');
    }
    return { pricing, signupUrl: signup.href };
  } catch {
    // Keep binding values out of the error response and logs.
    error(503, 'Pricing is temporarily unavailable');
  }
};
