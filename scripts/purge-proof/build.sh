#!/usr/bin/env bash
# Build the Core API and the Drive, Docs and Sheets artifacts that the purge
# proof runs. App checkouts are fresh clones of each repo's main branch unless
# PURGE_PROOF_<APP>_DIR points at an existing checkout.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
work="${PURGE_PROOF_WORK:-$root/.purge-proof}"
mkdir -p "$work/apps"

# Private dependencies resolve through the signed-in GitHub CLI.
git_env=(
  GIT_TERMINAL_PROMPT=0
  GIT_CONFIG_COUNT=3
  GIT_CONFIG_KEY_0=credential.https://github.com.helper GIT_CONFIG_VALUE_0=
  GIT_CONFIG_KEY_1=credential.https://github.com.helper GIT_CONFIG_VALUE_1='!gh auth git-credential'
  GIT_CONFIG_KEY_2=url.https://github.com/.insteadOf GIT_CONFIG_VALUE_2=ssh://git@github.com/
)

checkout() {
  local repo="$1" override="$2" dir
  if [[ -n "$override" ]]; then
    printf '%s\n' "$override"
    return
  fi
  dir="$work/apps/$repo"
  if [[ ! -d "$dir/.git" ]]; then
    env "${git_env[@]}" git clone --quiet --depth 1 --branch main \
      "https://github.com/TogetherWeOwn/$repo.git" "$dir" >&2
  else
    env "${git_env[@]}" git -C "$dir" fetch --quiet --depth 1 origin main >&2
    git -C "$dir" checkout --quiet --detach FETCH_HEAD >&2
  fi
  printf '%s\n' "$dir"
}

build_wasm() {
  (cd "$1" && worker-build --release -- --locked >&2)
}

drive="$(checkout riaklo-drive "${PURGE_PROOF_DRIVE_DIR:-}")"
docs="$(checkout riaklo-docs "${PURGE_PROOF_DOCS_DIR:-}")"
sheets="$(checkout riaklo-sheets "${PURGE_PROOF_SHEETS_DIR:-}")"

for dir in "$root" "$root/workers/api"; do
  if [[ ! -x "$dir/node_modules/.bin/wrangler" ]]; then (cd "$dir" && npm ci --no-audit --no-fund >&2); fi
done
build_wasm "$root/workers/api"
build_wasm "$drive/workers/api"
build_wasm "$docs/workers/api"
build_wasm "$sheets/workers/api"
(
  cd "$drive/web"
  [[ -x node_modules/.bin/wrangler ]] || env "${git_env[@]}" npm ci --no-audit --no-fund >&2
  npm run build >&2
  npx --no-install wrangler deploy --config wrangler.toml --env lifecycle --dry-run \
    --outdir .svelte-kit/purge-proof-worker >&2
)

sha() { git -C "$1" rev-parse HEAD; }
# Evidence names the exact commits. Local edits mark the run as not current.
clean() { [[ -z "$(git -C "$1" status --porcelain --untracked-files=no)" ]] && echo true || echo false; }
cat >"$work/artifacts.json" <<JSON
{
  "core": {"dir": "$root", "commit": "$(sha "$root")", "clean": $(clean "$root")},
  "drive": {"dir": "$drive", "commit": "$(sha "$drive")", "clean": $(clean "$drive")},
  "docs": {"dir": "$docs", "commit": "$(sha "$docs")", "clean": $(clean "$docs")},
  "sheets": {"dir": "$sheets", "commit": "$(sha "$sheets")", "clean": $(clean "$sheets")}
}
JSON
printf 'Artifacts recorded in %s\n' "$work/artifacts.json"
