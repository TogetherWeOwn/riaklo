#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

npx --no-install svelte-kit sync
npm run build
bash scripts/bundle-test-site.sh
