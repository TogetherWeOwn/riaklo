#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
work="${PURGE_PROOF_WORK:-$root/.purge-proof}"
mkdir -p "$work/apps"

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

entry() {
  local commit changes clean=false
  commit="$(git -C "$1" rev-parse HEAD)" || return
  changes="$(git -C "$1" status --porcelain --untracked-files=no)" || return
  [[ -n "$changes" ]] || clean=true
  printf '{"dir": "%s", "commit": "%s", "clean": %s}' "$1" "$commit" "$clean"
}
core_entry="$(entry "$root")"
drive_entry="$(entry "$drive")"
docs_entry="$(entry "$docs")"
sheets_entry="$(entry "$sheets")"
cat >"$work/artifacts.json" <<JSON
{
  "core": $core_entry,
  "drive": $drive_entry,
  "docs": $docs_entry,
  "sheets": $sheets_entry
}
JSON
printf 'Artifacts recorded in %s\n' "$work/artifacts.json"
