export type TermsAcceptance = Readonly<{
  termsVersion: string;
  acceptedAt: string;
}>;

export async function versionOfTerms(terms: string) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(terms));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

export function termsDigest(terms: string, config: string, appName: string) {
  return versionOfTerms([terms, config, appName].join('\0'));
}

export function acceptTerms(form: FormData, currentVersion: string): TermsAcceptance | undefined {
  const accepted = form.getAll('acceptTerms');
  const versions = form.getAll('termsVersion');
  if (accepted.length === 1 && accepted[0] === 'yes' && versions.length === 1 && versions[0] === currentVersion) {
    return { termsVersion: currentVersion, acceptedAt: new Date().toISOString() };
  }
}
