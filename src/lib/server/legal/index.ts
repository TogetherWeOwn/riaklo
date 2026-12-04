import { error } from '@sveltejs/kit';
import config from './config.json';
import previewConfig from './preview.json';
import privacy from './privacy.md?raw';
import terms from './terms.md?raw';
import { isLegalPreview, renderLegal } from './render';

const documents = { privacy, terms };

export function legalDocument(document: keyof typeof documents, url: URL, appName: string, previewBinding?: string) {
  const preview = isLegalPreview(url, previewBinding);
  try {
    return {
      html: renderLegal(documents[document], { ...(preview ? previewConfig : config), APP_NAME: appName }),
      preview
    };
  } catch {
    error(503, 'Legal document unavailable');
  }
}
