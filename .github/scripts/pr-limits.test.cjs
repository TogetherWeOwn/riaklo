const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");
const { enforceOpenLimit } = require("./pr-limits.cjs");

const startDir = process.cwd();
let dir;
test.afterEach(() => {
  process.chdir(startDir);
  fs.rmSync(dir, { recursive: true, force: true });
});

function lists({ exemptions = "github:maintainer\n" } = {}) {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), "pr-limits-"));
  fs.mkdirSync(path.join(dir, ".github"));
  fs.writeFileSync(path.join(dir, ".github/TRIAGE_EXEMPTIONS.td"), exemptions);
  fs.writeFileSync(path.join(dir, ".github/VOUCHED.td"), "github:friend\n-github:banned spam\n");
  process.chdir(dir);
}

function openLimitRun({ action = "opened", sender = "banned", dryRun = false } = {}) {
  const writes = [];
  const write = (name) => async (params) => writes.push({ name, number: params.issue_number ?? params.pull_number });
  return {
    writes,
    options: {
      dryRun,
      core: { info() {}, notice() {}, warning() {} },
      context: {
        repo: { owner: "example", repo: "app" },
        payload: {
          action,
          sender: { login: sender },
          pull_request: { number: 7, user: { login: "banned", type: "User" }, labels: [] },
        },
      },
      github: {
        rest: {
          repos: { getCollaboratorPermissionLevel: async () => ({ data: { permission: "read" } }) },
          issues: { createComment: write("comment"), addLabels: write("label"), removeLabel: write("unlabel") },
          pulls: { update: write("close") },
        },
        graphql: async () => ({ search: { nodes: [] } }),
      },
    },
  };
}

test("a denounced author's PR is closed", async () => {
  lists();
  const { options, writes } = openLimitRun();
  await enforceOpenLimit(options);
  assert.deepEqual(writes, [{ name: "comment", number: 7 }, { name: "close", number: 7 }]);
});

test("a dry run closes nothing", async () => {
  lists();
  const { options, writes } = openLimitRun({ dryRun: true });
  await enforceOpenLimit(options);
  assert.deepEqual(writes, []);
});

test("a reopen by someone other than the author overrides the limit", async () => {
  lists();
  const { options, writes } = openLimitRun({ action: "reopened", sender: "Maintainer" });
  await enforceOpenLimit(options);
  assert.deepEqual(writes, []);
});

for (const [label, exemptions] of [
  ["is empty", ""],
  ["holds only comments", "# nobody yet\n"],
  ["has a malformed line", "github:maintainer\nmaintainer2\n"],
]) {
  test(`an exemption list that ${label} stops the run before any write`, async () => {
    lists({ exemptions });
    const { options, writes } = openLimitRun();
    await assert.rejects(enforceOpenLimit(options), /TRIAGE_EXEMPTIONS\.td/);
    assert.deepEqual(writes, []);
  });
}
