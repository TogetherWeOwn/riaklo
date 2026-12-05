import type { Config } from '@sveltejs/kit';

export const documentCsp: NonNullable<NonNullable<Config['kit']>['csp']>;
export function secureResponse(headers: Headers, formRedirectOrigins?: readonly string[]): string | undefined;
export function withinRateLimit(
  binding: { limit(options: { key: string }): Promise<{ success: boolean }> } | undefined,
  request: Request,
  scope?: string
): Promise<boolean>;
