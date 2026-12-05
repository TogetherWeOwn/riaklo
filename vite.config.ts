import adapter from '@sveltejs/adapter-cloudflare';
import { sveltekit } from '@sveltejs/kit/vite';
import { defineConfig } from 'vite';
import { documentCsp } from './src/lib/edge-security.js';

export default defineConfig({
  plugins: [sveltekit({
    adapter: adapter({ config: 'workers/web/svelte-build.toml' }),
    // The account Worker serves the session page on the issuer origin.
    inlineStyleThreshold: 8192,
    csp: documentCsp
  })]
});
