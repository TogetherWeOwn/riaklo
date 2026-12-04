import adapter from '@sveltejs/adapter-cloudflare';

export default {
  kit: { adapter: adapter({ config: 'workers/web/svelte-build.toml' }) }
};
