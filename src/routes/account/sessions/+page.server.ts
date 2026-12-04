import { error } from '@sveltejs/kit';
import type { PageServerLoad } from './$types';

export const load: PageServerLoad = ({ platform }) => {
  const view = platform?.env.MEMBER_SESSIONS;
  if (!view) error(404);
  return view;
};
