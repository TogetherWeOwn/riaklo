import { error } from '@sveltejs/kit';
import type { RequestEvent } from '@sveltejs/kit';
import type { SuitePlan, SuiteV1 } from '#lib/Shell.svelte';

export interface AccountSuitePage {
  suite: SuiteV1;
  plans: { checkout: string; plan: SuitePlan }[];
  csrf_token: string;
  close_account: boolean;
  closing: boolean;
  storage_quote: {
    quote_id: string;
    period_end: number;
    included_storage_bytes: number;
    retained_bytes: number;
    extra_storage_gb: number;
    rate_microusd_per_gb_month: number;
    projected_charge_cents: number;
    monthly_spend_cap_cents: number;
  } | null;
}

export function accountSuitePage({ locals }: Pick<RequestEvent, 'locals'>): AccountSuitePage {
  const view = locals.env.MEMBER_SUITE;
  if (!view) error(404);
  return view;
}
