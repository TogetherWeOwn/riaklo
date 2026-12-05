export function appName(env: App.Locals['env']) {
  return env.APP_NAME ?? process.env.APP_NAME ?? 'Account';
}
