"""Fail a PR when a shipped Worker's gzip-compressed wasm grows past its budget.

A free, deterministic check with no network and no AI. `check` measures each
artifact listed in the budget file and fails when its gzip size is more than
`tolerance_percent` above the committed budget. `update` rewrites the budget from
the current build; run it only when a size change is intended.

Exit codes: 0 within budget, 1 over budget, 2 the check could not run (missing
or empty artifact, malformed budget, bad arguments). The check fails closed.

The size is `len(gzip.compress(data, compresslevel=9, mtime=0))`: no timestamp
and no file name go into the stream, so the same bytes always give the same size
for one zlib build. Another zlib build can differ by a few bytes, far inside the
tolerance.
"""

import argparse
import gzip
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
BUDGET = ".github/wasm-budget.json"
UPDATE_COMMAND = "python3 -B .github/scripts/wasm_budget.py update"
WASM_MAGIC = b"\x00asm"
MAX_TOLERANCE_PERCENT = 50
NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
TOP_KEYS = {"tolerance_percent", "artifacts"}
ARTIFACT_KEYS = {"path", "gzip_bytes"}


class BudgetError(Exception):
    """The check cannot run or the budget cannot be trusted."""


def reject_duplicates(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def load_budget(path):
    """Return (tolerance_percent, {name: {"path": str, "gzip_bytes": int}})."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise BudgetError(f"Cannot read the budget file {path}: {error.strerror or error}") from error
    except UnicodeDecodeError as error:
        raise BudgetError(f"The budget file {path} is not UTF-8 text") from error
    try:
        data = json.loads(text, object_pairs_hook=reject_duplicates)
    except ValueError as error:
        raise BudgetError(f"The budget file {path} is not valid JSON: {error}") from error
    if not isinstance(data, dict) or set(data) != TOP_KEYS:
        raise BudgetError(
            f"The budget file {path} must hold exactly the keys {sorted(TOP_KEYS)}; "
            f"found {sorted(data) if isinstance(data, dict) else type(data).__name__}"
        )
    tolerance = data["tolerance_percent"]
    if not is_int(tolerance) or not 0 <= tolerance <= MAX_TOLERANCE_PERCENT:
        raise BudgetError(
            f"tolerance_percent in {path} must be a whole number from 0 to {MAX_TOLERANCE_PERCENT}; found {tolerance!r}"
        )
    artifacts = data["artifacts"]
    if not isinstance(artifacts, dict) or not artifacts:
        raise BudgetError(f"artifacts in {path} must be a non-empty object")
    for name, entry in artifacts.items():
        if not NAME.fullmatch(name):
            raise BudgetError(f"Artifact name {name!r} in {path} must match {NAME.pattern}")
        if not isinstance(entry, dict) or set(entry) != ARTIFACT_KEYS:
            raise BudgetError(f"Artifact {name} in {path} must hold exactly the keys {sorted(ARTIFACT_KEYS)}")
        relative = entry["path"]
        if (
            not isinstance(relative, str)
            or not relative
            or "\\" in relative
            or Path(relative).is_absolute()
            or ".." in Path(relative).parts
        ):
            raise BudgetError(f"Artifact {name} in {path} needs a relative path inside the repository; found {relative!r}")
        if not is_int(entry["gzip_bytes"]) or entry["gzip_bytes"] <= 0:
            raise BudgetError(f"Artifact {name} in {path} needs a positive whole-number gzip_bytes; found {entry['gzip_bytes']!r}")
    return tolerance, artifacts


def gzip_size(path, name):
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise BudgetError(
            f"Artifact {name}: cannot read {path} ({error.strerror or error}). Build the Worker first with "
            "`worker-build --release . --locked` in workers/api."
        ) from error
    if not data:
        raise BudgetError(f"Artifact {name}: {path} is empty")
    if not data.startswith(WASM_MAGIC):
        raise BudgetError(f"Artifact {name}: {path} is not a WebAssembly module")
    return len(gzip.compress(data, compresslevel=9, mtime=0))


def limit_bytes(budget, tolerance):
    """Largest passing size: actual * 100 <= budget * (100 + tolerance)."""
    return budget * (100 + tolerance) // 100


def delta_percent(actual, budget):
    return f"{(actual - budget) * 100 / budget:+.3f}%"


def measure(artifacts, root, overrides):
    unknown = sorted(set(overrides) - set(artifacts))
    if unknown:
        raise BudgetError(f"--artifact names {', '.join(unknown)} are not in the budget; known: {', '.join(sorted(artifacts))}")
    sizes, errors = {}, []
    for name, entry in artifacts.items():
        path = overrides.get(name, root / entry["path"])
        try:
            sizes[name] = gzip_size(path, name)
        except BudgetError as error:
            errors.append(str(error))
    return sizes, errors


def judge(tolerance, artifacts, sizes):
    rows, hints, failures = [], [], []
    for name, entry in artifacts.items():
        if name not in sizes:
            continue
        budget, actual = entry["gzip_bytes"], sizes[name]
        limit = limit_bytes(budget, tolerance)
        over = actual * 100 > budget * (100 + tolerance)
        shrunk = actual * 100 < budget * (100 - tolerance)
        status = "FAIL" if over else "ok, below budget" if shrunk else "ok"
        rows.append((name, budget, actual, delta_percent(actual, budget), limit, status))
        if over:
            failures.append(
                f"Artifact {name} grew to {actual:,} gzip bytes ({delta_percent(actual, budget)}), above the "
                f"{tolerance}% limit of {limit:,} bytes over its {budget:,} byte budget. Shrink the Worker, or if the "
                f"growth is intended, build it and run `{UPDATE_COMMAND}`, then commit {BUDGET}."
            )
        elif shrunk:
            hints.append(
                f"Artifact {name} is {actual:,} gzip bytes, more than {tolerance}% below its {budget:,} byte budget "
                f"({delta_percent(actual, budget)}). Ratchet the budget down: build the Worker, run `{UPDATE_COMMAND}` "
                f"and commit {BUDGET}."
            )
    return rows, hints, failures


def render(tolerance, rows):
    lines = [
        "### Worker wasm gzip budget",
        "",
        f"Tolerance: {tolerance}% over budget. Sizes are gzip -9 bytes.",
        "",
        "| Artifact | Budget | Actual | Delta | Limit | Status |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    lines += [f"| {name} | {budget:,} | {actual:,} | {delta} | {limit:,} | {status} |" for name, budget, actual, delta, limit, status in rows]
    return "\n".join(lines) + "\n"


def append_summary(text):
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def check(args):
    tolerance, artifacts = load_budget(args.budget)
    sizes, errors = measure(artifacts, args.root, args.overrides)
    rows, hints, failures = judge(tolerance, artifacts, sizes)
    report = render(tolerance, rows) if rows else "### Worker wasm gzip budget\n"
    messages = errors + failures + hints
    if messages:
        report += "\n" + "\n".join(f"- {message}" for message in messages) + "\n"
    print(report, end="")
    append_summary(report)
    for message in errors + failures:
        print(f"::error::{message}", file=sys.stderr)
    return 2 if errors else 1 if failures else 0


def update(args):
    tolerance, artifacts = load_budget(args.budget)
    sizes, errors = measure(artifacts, args.root, args.overrides)
    if errors:
        raise BudgetError("; ".join(errors) + " The budget file was not changed.")
    for name, entry in artifacts.items():
        print(f"{name}: {entry['gzip_bytes']:,} -> {sizes[name]:,} gzip bytes")
        entry["gzip_bytes"] = sizes[name]
    document = {"tolerance_percent": tolerance, "artifacts": artifacts}
    Path(args.budget).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {args.budget}. Review and commit it with the change that moved the size.")
    return 0


def parse_override(value):
    name, separator, path = value.partition("=")
    if not separator or not name or not path:
        raise argparse.ArgumentTypeError("expected NAME=PATH")
    return name, Path(path)


def parse_args(argv):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", type=Path, default=ROOT, help="repository root that artifact paths are relative to")
    common.add_argument("--budget", type=Path, help=f"budget file (default: <root>/{BUDGET})")
    common.add_argument(
        "--artifact", dest="overrides_list", action="append", default=[], type=parse_override, metavar="NAME=PATH",
        help="measure PATH instead of the budgeted path for NAME (repeatable)",
    )
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], epilog="With no command, `check` runs.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", parents=[common], help="fail when an artifact is more than the tolerance over its budget")
    commands.add_parser("update", parents=[common], help="rewrite the budget from the current build; run only on purpose")
    if not any(arg in ("check", "update", "-h", "--help") for arg in argv):
        argv = ["check", *argv]
    args = parser.parse_args(argv)
    args.budget = args.budget or args.root / BUDGET
    names = [name for name, _ in args.overrides_list]
    if len(names) != len(set(names)):
        parser.error("--artifact names must be unique")
    args.overrides = dict(args.overrides_list)
    return args


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return {"check": check, "update": update}[args.command](args)
    except BudgetError as error:
        print(f"::error::The wasm budget check could not run, so it fails closed. {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
