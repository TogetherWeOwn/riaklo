import { error } from '@sveltejs/kit';
import type { SuitePlan, SuiteV1 } from '$lib/Shell.svelte';

export interface AccountSuitePage {
  suite: SuiteV1;
  plans: { checkout: string; plan: SuitePlan }[];
  csrf_token: string;
}

export function accountSuitePage({ platform }: { platform?: App.Platform }): AccountSuitePage {
  const env = platform?.env as (App.Platform['env'] & { MEMBER_SUITE?: AccountSuitePage }) | undefined;
  const view = env?.MEMBER_SUITE;
  if (!view) error(404);
  return view;
}
