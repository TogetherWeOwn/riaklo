import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib


ROOT = Path(__file__).resolve().parents[2]
CONFIGS = ("wrangler.toml", "workers/api/wrangler.toml")
UNGATED_FLAGS = {"PRICING_PAGE_ENABLED"}


def release_vars():
    return os.environ | json.loads(os.environ.get("RELEASE_VARS") or "{}")


def check_production_flags(root, sha, release_record, approvals):
    for path in CONFIGS:
        with (root / path).open("rb") as file:
            bindings = tomllib.load(file)["env"]["production"].get("vars", {})
        for flag in sorted(bindings):
            if not flag.endswith("_ENABLED") or flag in UNGATED_FLAGS:
                continue
            value = bindings[flag]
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


def main():
    if sys.argv[1:] == ["legal-mode"]:
        try:
            print(legal_mode(ROOT))
        except ValueError as error:
            raise SystemExit(str(error)) from None
        return
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    try:
        check_production_flags(ROOT, sha, os.environ.get("RELEASE_RECORD", ""), release_vars())
    except ValueError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
