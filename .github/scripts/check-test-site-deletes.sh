#!/usr/bin/env bash
set -euo pipefail
pattern='\b(cloudflare|cf)\("DELETE"|"DELETE", *f?["'"'"'](workers/scripts|d1/database)|wrangler[^|;]*\bdelete\b'
owner=.github/scripts/test_site_sweep.py
changed="$(git diff --name-only --diff-filter=AMR HEAD^1 HEAD -- .github scripts workers)"
new=()
while IFS= read -r file; do
  [[ -z "$file" || "$file" == "$owner" || "$file" == */tests/* || "$file" == *.md ]] && continue
  grep -qE "$pattern" "$file" || continue
  before="$(git show "HEAD^1:$file" 2>/dev/null)" || before=""
  grep -qE "$pattern" <<<"$before" || new+=("$file")
done <<<"$changed"
if ((${#new[@]})); then
  printf '::error file=%s::deletes Cloudflare test-site resources itself. Delete them with: python3 .github/scripts/test_site_sweep.py --project riaklo --workers-and-d1 --only <ts-riaklo-key> --delete-site --apply. It checks the ts-riaklo- prefix and the exact key.\n' "${new[@]}"
  exit 1
fi
