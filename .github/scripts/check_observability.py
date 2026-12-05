"""Check the Workers Logs and Traces settings used by every Wrangler environment."""

import subprocess
import tomllib
from pathlib import Path


def check(label, observability):
    if not all(
        flag is True
        for flag in (
            observability.get("enabled"),
            observability.get("logs", {}).get("enabled"),
            observability.get("traces", {}).get("enabled"),
        )
    ):
        raise SystemExit(f"{label}: enable observability, Workers Logs and Traces")


def main():
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "*wrangler*.toml"], text=True
    ).strip("\0").split("\0")
    for path in paths:
        if path in (
            "workers/api/cost-report/wrangler.test.toml",
            "workers/api/weekly-readout/wrangler.test.toml",
        ):
            # The smokes check the rendered config after copying API settings.
            continue
        config = tomllib.loads(Path(path).read_text())
        default = config.get("observability", {})
        check(path, default)
        for name, env in config.get("env", {}).items():
            # Wrangler inherits the entire table if the environment omits it.
            check(f"{path} ({name})", env.get("observability", default))


if __name__ == "__main__":
    main()
