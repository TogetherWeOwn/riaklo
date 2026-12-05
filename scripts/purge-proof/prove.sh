#!/usr/bin/env bash
# One-command Kofra purge proof. See docs/privacy/purge-proof.md.
#   prove.sh [--grant FILE] [--workers-dev CLOUDFLARE_ENV_FILE] [--evidence FILE]
# Without --grant the run uses the local Kofra stand-in. With --workers-dev it
# deploys the Core test site, runs against it and deletes it afterwards.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
grant="" cloudflare="" evidence="$root/.purge-proof/evidence.json"
while (($#)); do
  case "$1" in
    --grant) grant="$2"; shift 2 ;;
    --workers-dev) cloudflare="$2"; shift 2 ;;
    --evidence) evidence="$2"; shift 2 ;;
    *) echo "Unknown option $1" >&2; exit 2 ;;
  esac
done

bash "$root/scripts/purge-proof/build.sh"
run=(node "$root/scripts/purge-proof/run.mjs" --evidence "$evidence")
[[ -n "$grant" ]] && run+=(--kofra-env "$grant")
if [[ -n "$cloudflare" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$cloudflare"
  set +a
  node "$root/scripts/purge-proof/test-site.mjs" check
  node "$root/scripts/purge-proof/test-site.mjs" up
  trap 'node "$root/scripts/purge-proof/test-site.mjs" down' EXIT
  run+=(--core-site "$root/.purge-proof/site.json")
fi
"${run[@]}"
