"""Require a flag-specific approval for the exact production release."""

import os
from pathlib import Path
import re
import subprocess
import sys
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


def legal_mode(root):
    """Return "draft" while public sign-up is closed and the web profile asks for draft documents.

    Anything else is "final": the production build then needs the published legal values.
    """
    with (root / "wrangler.toml").open("rb") as file:
        web = tomllib.load(file)["env"]["production"].get("vars", {})
    with (root / "workers/api/wrangler.toml").open("rb") as file:
        api = tomllib.load(file)["env"]["production"].get("vars", {})
    draft = web.get("LEGAL_DRAFT", "false")
    if draft not in ("true", "false"):
        raise ValueError('wrangler.toml: LEGAL_DRAFT must be "false" or "true"')
    if draft == "false":
        return "final"
    if api.get("SIGNUP_OPEN", "false") != "false" or web.get("ACCOUNT_SIGNUP_URL"):
        raise ValueError("Draft legal documents are allowed only while public sign-up is closed")
    return "draft"


def check_legal_alignment(root):
    """The issuer and the web build must hash the same Terms source."""
    with (root / "wrangler.toml").open("rb") as file:
        web = tomllib.load(file)["env"]["production"].get("vars", {})
    with (root / "workers/api/wrangler.toml").open("rb") as file:
        api = tomllib.load(file)["env"]["production"].get("vars", {})
    if web.get("LEGAL_DRAFT", "false") != api.get("LEGAL_DRAFT", "false"):
        raise ValueError("LEGAL_DRAFT must match in the web and API production profiles")


def main():
    if sys.argv[1:] == ["legal-mode"]:
        try:
            print(legal_mode(ROOT))
        except ValueError as error:
            raise SystemExit(str(error)) from None
        return
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    try:
        check_production_flags(ROOT, sha, os.environ.get("RELEASE_RECORD", ""), os.environ)
        check_legal_alignment(ROOT)
    except ValueError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
