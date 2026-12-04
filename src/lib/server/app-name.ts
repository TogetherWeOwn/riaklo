import { env } from '$env/dynamic/private';

export function appName(platform: App.Platform | undefined) {
  return platform?.env.APP_NAME ?? env.APP_NAME ?? 'Account';
}
