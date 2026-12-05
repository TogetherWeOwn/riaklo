import { error } from '@sveltejs/kit';
import type { RequestEvent } from '@sveltejs/kit';
import type { SuitePlan, SuiteV1 } from '#lib/Shell.svelte';

export interface AccountSuitePage {
  suite: SuiteV1;
  plans: { checkout: string; plan: SuitePlan }[];
  csrf_token: string;
}

export function accountSuitePage({ locals }: Pick<RequestEvent, 'locals'>): AccountSuitePage {
  const view = locals.env.MEMBER_SUITE;
  if (!view) error(404);
  return view;
}
