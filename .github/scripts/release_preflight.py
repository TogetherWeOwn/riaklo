"""Require a flag-specific approval for the exact production release."""

import os
from pathlib import Path
import re
import subprocess
import tomllib


ROOT = Path(__file__).resolve().parents[2]
CONFIGS = ("wrangler.toml", "workers/api/wrangler.toml")
FLAGS = ("PAID_BILLING_ENABLED", "REVISION_COMPACTION_ENABLED", "WEEKLY_RECORD_ENABLED")


def check_production_flags(root, sha, release_record, approvals):
    for path in CONFIGS:
        with (root / path).open("rb") as file:
            bindings = tomllib.load(file)["env"]["production"].get("vars", {})
        for flag in FLAGS:
            value = bindings.get(flag, "false")
            if value == "false":
                continue
            if value != "true":
                raise ValueError(f'{path}: {flag} must be "false" or "true"')
            name = flag.removesuffix("_ENABLED") + "_RELEASE_APPROVAL"
            if not (
                re.fullmatch(r"[a-f0-9]{40}", sha)
                and re.fullmatch(r"mcp:[a-f0-9-]{36}|https://[^\s]+", release_record)
                and approvals.get(name) == f"{sha} {release_record}"
            ):
                raise ValueError(f"{path}: {flag} requires {name} for this commit and release record")


def main():
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    try:
        check_production_flags(ROOT, sha, os.environ.get("RELEASE_RECORD", ""), os.environ)
    except ValueError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
