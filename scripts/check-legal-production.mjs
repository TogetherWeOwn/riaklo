import { readFileSync } from 'node:fs';
import { renderLegal } from '../src/lib/server/legal/render.ts';

const directory = new URL('../src/lib/server/legal/', import.meta.url);
const read = (file) => readFileSync(new URL(file, directory), 'utf8');
const config = JSON.parse(read('config.json'));

try {
  if (!process.env.PRIVACY_EFFECTIVE_DATE) {
    throw new Error('Set PRIVACY_EFFECTIVE_DATE to the privacy notice publication day (YYYY-MM-DD).');
  }
  for (const document of ['privacy', 'terms']) {
    const values = { ...config, APP_NAME: process.env.APP_NAME };
    if (document === 'privacy') values.LEGAL_EFFECTIVE_DATE = process.env.PRIVACY_EFFECTIVE_DATE;
    renderLegal(read(`${document}.md`), values);
  }
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
