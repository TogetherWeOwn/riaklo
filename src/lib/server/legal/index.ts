import { error } from '@sveltejs/kit';
import configSource from './config.json?raw';
import previewSource from './preview.json?raw';
import privacy from './privacy.md?raw';
import terms from './terms.md?raw';
import { versionOfTerms } from './acceptance';
import { isLegalDraft, isLegalPreview, renderLegal } from './render';

const config = JSON.parse(configSource);
const previewConfig = JSON.parse(previewSource);
const documents = { privacy, terms };

export function termsRevision(appName: string, preview: boolean) {
  // The issuer generates the same digest from these source files and APP_NAME.
  return versionOfTerms([terms, preview ? previewSource : configSource, appName].join('\0'));
}

export function legalDocument(
  document: keyof typeof documents,
  url: URL,
  appName: string,
  previewBinding?: string,
  privacyEffectiveDate?: string,
  draftBinding?: string
) {
  const preview = isLegalPreview(url, previewBinding) || isLegalDraft(draftBinding);
  const values = { ...(preview ? previewConfig : config), APP_NAME: appName };
  try {
    return {
      html: renderLegal(documents[document], !preview && document === 'privacy'
        ? { ...values, LEGAL_EFFECTIVE_DATE: privacyEffectiveDate }
        : values),
      preview
    };
  } catch {
    error(503, 'Legal document unavailable');
  }
}
