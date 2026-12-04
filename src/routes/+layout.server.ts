import { appName } from '$lib/server/app-name';
import type { LayoutServerLoad } from './$types';

export const load: LayoutServerLoad = ({ platform }) => ({
  appName: appName(platform)
});
