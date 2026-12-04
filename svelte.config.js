import adapter from '@sveltejs/adapter-cloudflare';

export default {
  kit: {
    adapter: adapter({ config: 'workers/web/svelte-build.toml' }),
    // The account Worker serves the session page on the issuer origin.
    inlineStyleThreshold: 8192
  }
};
