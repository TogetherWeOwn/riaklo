#!/usr/bin/env bash
set -euo pipefail

rust=false
web=false
workers=false

paths=$(mktemp)
trap 'rm -f -- "$paths"' EXIT
# Include both sides of renames and preserve unusual file names.
if git diff --no-renames --name-only -z "$1" "$2" -- > "$paths"; then
  while IFS= read -r -d '' path; do
    case "$path" in
      docs/*)
        ;;
      src/lib/server/legal/*.md)
        web=true
        ;;
      *wrangler*.toml)
        rust=true web=true workers=true
        ;;
      Cargo.toml|Cargo.lock|rust-toolchain*|crates/core/*)
        rust=true workers=true
        if [[ "$path" == crates/core/tests/fixtures/* ]]; then web=true; fi
        ;;
      crates/kofra-s3/*)
        rust=true
        ;;
      workers/api/tests/billing-store.test.mjs|workers/api/tests/metering-store.test.mjs)
        web=true
        ;;
      workers/api/src/billing/*.sql|workers/api/migrations/*)
        rust=true web=true workers=true
        ;;
      workers/api/tests/*|workers/api/scripts/*|workers/api/package*.json)
        workers=true
        ;;
      workers/api/src/*|workers/api/cost-report/*|workers/api/Cargo.toml)
        rust=true workers=true
        ;;
      src/*|workers/web/*|package*.json|vite.config.*|tsconfig.json|scripts/wait-for-worker.mjs)
        web=true workers=true
        ;;
      scripts/*|.github/scripts/test_site_sweep.py|.github/scripts/tests/test_test_site_sweep.py)
        web=true
        ;;
      AGENTS.md)
        ;;
      *)
        # Unknown build inputs and CI workflow changes must get full coverage.
        rust=true web=true workers=true
        break
        ;;
    esac
  done < "$paths"
else
  echo 'Could not diff the PR against its base. Running all checks.' >&2
  rust=true web=true workers=true
fi

printf 'rust=%s\nweb=%s\nworkers=%s\n' "$rust" "$web" "$workers"
