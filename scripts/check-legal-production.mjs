import { readFileSync } from 'node:fs';
import { renderLegal } from '../src/lib/server/legal/render.ts';

const directory = new URL('../src/lib/server/legal/', import.meta.url);
const read = (file) => readFileSync(new URL(file, directory), 'utf8');
const config = JSON.parse(read('config.json'));

try {
  for (const document of ['privacy', 'terms']) {
    renderLegal(read(`${document}.md`), { ...config, APP_NAME: process.env.APP_NAME });
  }
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
