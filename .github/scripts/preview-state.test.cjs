const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { chmodSync, mkdtempSync, rmSync, writeFileSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { delimiter, join } = require("node:path");
const { test } = require("node:test");

// A `gh` that answers with one PR and applies the script's own --jq filter to it.
const FAKE_GH = '#!/usr/bin/env bash\nwhile [ "$1" != --jq ]; do shift; done\njq -c "$2" <<< "$PR"\n';

const added = (login, name = "preview") => ({ __typename: "LabeledEvent", actor: { login }, label: { name } });
const removed = { __typename: "UnlabeledEvent", label: { name: "preview" } };
const closed = { __typename: "ClosedEvent" };
const restored = added("github-actions");

function decide(state, labels, events) {
  const dir = mkdtempSync(join(tmpdir(), "preview-state-"));
  try {
    writeFileSync(join(dir, "gh"), FAKE_GH);
    chmodSync(join(dir, "gh"), 0o755);
    const pullRequest = {
      state,
      headRefOid: "abc",
      labels: { nodes: labels.map((name) => ({ name })) },
      timelineItems: { nodes: events },
    };
    const output = execFileSync("bash", [join(__dirname, "preview-state.sh")], {
      encoding: "utf8",
      env: {
        ...process.env,
        PATH: dir + delimiter + process.env.PATH,
        GITHUB_REPOSITORY: "owner/name",
        PR_NUMBER: "7",
        PR: JSON.stringify({ data: { repository: { pullRequest } } }),
      },
    });
    return JSON.parse(output);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const wanted = { head: "abc", gone: false, clear_label: false };
const stale = { head: "abc", gone: true, clear_label: true };
const unlabeled = { head: "abc", gone: true, clear_label: false };

for (const [name, state, labels, events, expected] of [
  ["a labeled PR", "OPEN", ["preview"], [added("someone")], wanted],
  ["a label nobody asked for since the close", "OPEN", ["preview"], [added("someone"), closed], stale],
  ["a label added again after the close", "OPEN", ["preview"], [added("someone"), closed, removed, added("someone")], wanted],
  ["another label after the close", "OPEN", ["preview"], [added("someone"), closed, added("someone", "size:M")], stale],
  ["a label put back after a failed delete", "OPEN", ["preview"], [added("someone"), removed, restored], stale],
  ["a new request before the label was put back", "OPEN", ["preview"], [closed, removed, added("someone"), restored], wanted],
  ["a request from a deleted account", "OPEN", ["preview"], [{ ...added("x"), actor: null }], wanted],
  ["a closed PR labeled again", "CLOSED", ["preview"], [added("someone"), closed, removed, added("someone")], stale],
  ["a merged PR", "MERGED", ["preview"], [added("someone"), closed], stale],
  ["an unlabeled PR", "OPEN", [], [added("someone"), removed], unlabeled],
]) {
  test(`preview-state.sh: ${name}`, () => {
    assert.deepEqual(decide(state, labels, events), expected);
  });
}
