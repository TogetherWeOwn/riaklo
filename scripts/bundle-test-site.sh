#!/usr/bin/env bash
set -euo pipefail

# Read the same test environment and asset directory Wrangler deploys.
assets_dir="$(node --input-type=module <<'JS'
import { unstable_readConfig } from 'wrangler';

const { assets } = unstable_readConfig({ config: 'wrangler.toml', env: 'test' }, { hideWarnings: true });
if (!assets?.directory) {
  throw new Error('Configure an assets directory for the Wrangler test environment.');
}
console.log(assets.directory);
JS
)"
if [[ ! -d "$assets_dir" ]]; then
  printf 'Missing test-site assets at %s. Run npm run build first.\n' "$assets_dir" >&2
  exit 1
fi

bundle=.svelte-kit/test-site
rm -rf -- "$bundle"
WRANGLER_SEND_METRICS=false npx --no-install wrangler deploy --config wrangler.toml \
  --dry-run --env test --outdir "$bundle/test-worker"
cp -a -- "$assets_dir" "$bundle/cloudflare"
