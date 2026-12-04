import { error } from '@sveltejs/kit';
import config from './config.json';
import previewConfig from './preview.json';
import privacy from './privacy.md?raw';
import terms from './terms.md?raw';
import { renderLegal } from './render';

const documents = { privacy, terms };

export function isLegalPreview(url: URL) {
  return url.hostname.endsWith('.workers.dev') || ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
}

export function legalDocument(document: keyof typeof documents, url: URL, appName: string) {
  const preview = isLegalPreview(url);
  try {
    return {
      html: renderLegal(documents[document], { ...(preview ? previewConfig : config), APP_NAME: appName }),
      preview
    };
  } catch {
    error(503, 'Legal document unavailable');
  }
}
