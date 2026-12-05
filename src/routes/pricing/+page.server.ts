import { error } from '@sveltejs/kit';
import { pricingCatalog } from '$lib/server/pricing-catalog';
import type { PageServerLoad } from './$types';

export const load: PageServerLoad = async ({ parent, platform }) => {
  const { pricingEnabled } = await parent();
  if (!pricingEnabled) error(404, 'Page not found');

  const { ACCOUNT_SIGNUP_URL, BILLING_CATALOG } = platform?.env ?? {};
  try {
    if (!ACCOUNT_SIGNUP_URL || !BILLING_CATALOG) throw new Error('Missing pricing configuration');
    const signup = new URL(ACCOUNT_SIGNUP_URL);
    if (signup.protocol !== 'https:' || signup.username || signup.password) {
      throw new Error('Invalid sign-up URL');
    }
    return { pricing: pricingCatalog(BILLING_CATALOG), signupUrl: signup.href };
  } catch {
    // Keep binding values out of the error response and logs.
    error(503, 'Pricing is temporarily unavailable');
  }
};
