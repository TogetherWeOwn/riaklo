import { env } from '$env/dynamic/private';
import type { LayoutServerLoad } from './$types';

export const load: LayoutServerLoad = ({ platform }) => ({
  appName: platform?.env.APP_NAME ?? env.APP_NAME ?? 'Account'
});
