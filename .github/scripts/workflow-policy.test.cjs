const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const { readdirSync, readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");

const read = (dir, files) =>
  files.map((file) => ({
    file,
    text: readFileSync(join(__dirname, "..", dir, file), "utf8").replace(/^\s*#.*\n/gm, ""),
  }));
const list = (dir) => readdirSync(join(__dirname, "..", dir));
const workflows = read("workflows", list("workflows").filter((f) => /\.ya?ml$/.test(f)));
const actions = read("actions", list("actions").map((name) => join(name, "action.yml")));

function jobs(text) {
  const body = text.split(/^jobs:\n/m)[1] ?? "";
  const found = {};
  for (const block of body.split(/^(?=  [\w-]+:\n)/m)) {
    const name = /^  ([\w-]+):\n/.exec(block)?.[1];
    if (name) found[name] = block;
  }
  return found;
}

const header = (block) => block.split(/^ {4}steps:\n/m)[0];
const steps = (block) => block.split(/^ {6}- /m).slice(1);
const condition = (text, indent) =>
  new RegExp(`^ {${indent}}if:(.*(?:\\n {${indent + 2}}.*)*)`, "m").exec(text)?.[1] ?? "";
const canWrite = (block) =>
  /contents: write|write-all|create-github-app-token|packages: write/.test(block);
const runsProjectCode = (block) =>
  /setup-ci-deps|setup-vp@|\b(?:vp|pnpm|npm|npx|yarn|bun|cargo|uv|pip|poetry|go|make) (?:install|i|ci|run|build|test|exec|sync|get|generate)\b/.test(
    block,
  );

for (const { file, text } of [...workflows, ...actions]) {
  test(`${file}: third-party actions are pinned to a full commit SHA`, () => {
    for (const m of text.matchAll(/^\s*-?\s*uses:\s*([^\s#]+)/gm)) {
      const ref = m[1];
      if (ref.startsWith("./") || ref.startsWith("$/") || ref.startsWith("docker://")) continue;
      assert.match(ref, /@[0-9a-f]{40}$/, `${ref} is not pinned to a commit SHA`);
    }
  });
}

for (const { file, text } of workflows) {
  test(`${file}: permissions are declared, at the top or on every job`, () => {
    if (/^permissions:/m.test(text)) return;
    for (const [name, block] of Object.entries(jobs(text))) {
      assert.match(header(block), /^ {4}permissions:/m, `${name} has no permissions block`);
    }
  });

  test(`${file}: secrets reach steps, never the whole workflow or job`, () => {
    const top = text.split(/^jobs:\n/m)[0];
    assert.doesNotMatch(top, /secrets\./, "workflow-level env holds a secret");
    for (const [name, block] of Object.entries(jobs(text))) {
      if (/^ {4}uses: /m.test(block)) continue; // reusable workflow call passes secrets: explicitly
      const env = /^ {4}env:\n((?: {6}.*\n)*)/m.exec(header(block))?.[1] ?? "";
      assert.doesNotMatch(env, /secrets\./, `${name} puts a secret in job-level env`);
    }
  });

  test(`${file}: no job both holds a write token and installs or runs project code`, () => {
    for (const [name, block] of Object.entries(jobs(text))) {
      if (/^ {4}uses: /m.test(block)) continue;
      assert.ok(!(canWrite(block) && runsProjectCode(block)), `${name} can write and runs code`);
    }
  });

  test(`${file}: a job in the production environment runs only on main`, () => {
    for (const [name, block] of Object.entries(jobs(text))) {
      if (!/^ {4}environment:(?: *production| *\n {6}name: *production) *$/m.test(header(block))) continue;
      assert.match(
        condition(header(block), 4),
        /github\.ref == 'refs\/heads\/main'/,
        `${name} could deploy another branch to production`,
      );
    }
  });

  if (/^\s*(?:pull_request_target|workflow_run):/m.test(text)) {
    test(`${file}: a pull_request_target or workflow_run workflow never checks out the pull request's code`, () => {
      assert.doesNotMatch(
        text,
        /^ *ref:.*(?:github\.(?:head_ref|event\.(?:pull_request\.head\.(?:sha|ref)|workflow_run\.head_(?:sha|branch)))|refs\/pull\/)/m,
        "this trigger runs with secrets; checking out the PR head runs untrusted code with them",
      );
    });
  }
}

test("release.yml: a preview release stays a draft and is never announced", () => {
  const { text } = workflows.find((w) => w.file === "release.yml");
  const publishing = Object.entries(jobs(text)).flatMap(([name, block]) =>
    steps(block)
      .filter((step) => /--draft=false|_WEBHOOK_URL/.test(step))
      .map((step) => ({ name, guards: condition(header(block), 4) + condition(" ".repeat(8) + step, 8) })),
  );
  assert.ok(publishing.length > 0, "release.yml has no step that publishes or announces a release");
  for (const { name, guards } of publishing) {
    assert.match(guards, /release_channel != 'preview'/, `${name} publishes or announces a preview release`);
  }
});

test("ci.yml: the required Check job needs every other job", () => {
  const { check, ...others } = jobs(workflows.find((w) => w.file === "ci.yml").text);
  const needs = /^ {4}needs:(.*\n(?: {6}.*\n)*)/m.exec(header(check))[1].match(/\w[\w-]*/g);
  const missing = Object.keys(others).filter((name) => !needs.includes(name));
  assert.deepEqual(
    missing,
    [],
    `Add ${missing.join(", ")} to check.needs in ci.yml. Branch protection requires only Check, so a job outside needs can fail and the pull request still merges.`,
  );
});

test("a job that checks out two commits builds their Workers with build-worker-pair", () => {
  for (const { file, text } of workflows) {
    for (const [name, block] of Object.entries(jobs(text))) {
      const trees = steps(block).filter((step) => /uses: actions\/checkout@/.test(step) && /^ {10}path: /m.test(step));
      assert.ok(
        trees.length < 2 || !block.includes("worker-build"),
        `${file} ${name}: use ./.github/actions/build-worker-pair. It installs the Worker dependencies of both commits before it builds them.`,
      );
    }
  }
});

test("pr-limits.yml: nothing is written until PR_LIMITS_ENFORCE is true", () => {
  const { text } = workflows.find((w) => w.file === "pr-limits.yml");
  const callers = Object.values(jobs(text))
    .flatMap(steps)
    .filter((step) => step.includes("pr-limits.cjs"));
  assert.ok(callers.length > 0, "pr-limits.yml no longer runs pr-limits.cjs");
  for (const step of callers) {
    assert.match(step, /DRY_RUN: \$\{\{ vars\.PR_LIMITS_ENFORCE != 'true' (?:\|\||\}\})/);
    assert.match(step, /dryRun: process\.env\.DRY_RUN === "true"/);
  }
});

test("a github-script step that retries makes only read calls", () => {
  const writeCall =
    /(?<!core)\.(?:create|update|delete|remove|add|merge|upload|set)[A-Z]\w*\(|mutation\s*[{(]|request\(\s*["'`](?:POST|PUT|PATCH|DELETE)\b/;
  for (const { file, text } of workflows) {
    for (const [name, block] of Object.entries(jobs(text))) {
      for (const step of steps(block)) {
        if (!/uses: actions\/github-script@/.test(step) || !/^ +retries:/m.test(step)) continue;
        const sources = [["inline script", step]];
        for (const [, path] of step.matchAll(/require\(["']\.\/(\.github\/scripts\/[\w.-]+)["']\)/g)) {
          sources.push([path, readFileSync(join(__dirname, "..", "..", path), "utf8")]);
        }
        for (const [source, code] of sources) {
          assert.doesNotMatch(code, writeCall, `${file} ${name}: ${source} writes, and retries would repeat the write`);
        }
      }
    }
  }
});

test("ci.yml: Check requires a successful secret scan", () => {
  const { text } = workflows.find((w) => w.file === "ci.yml");
  const { check } = jobs(text);
  const needs = /needs:\s*\[([^\]]+)\]/.exec(header(check))[1].match(/[\w-]+/g);
  const script = /run: \|\n([\s\S]+)/.exec(check)[1];

  for (const result of ["success", "failure", "cancelled", "skipped"]) {
    const results = Object.fromEntries(
      needs.map((name) => [name, { result: name === "secret-scan" ? result : "success" }]),
    );
    const run = spawnSync("bash", ["-eo", "pipefail", "-c", script], {
      env: { PATH: process.env.PATH, RESULTS: JSON.stringify(results) },
      encoding: "utf8",
    });
    assert.equal(run.status, result === "success" ? 0 : 1, `secret-scan ${result}\n${run.stdout}${run.stderr}`);
  }
});

test("ci.yml never reruns a failed step", () => {
  const { text } = workflows.find((w) => w.file === "ci.yml");
  assert.doesNotMatch(text, /retr(?:y|ies)|rerun|--test-retries/i, "ci.yml reruns a step. Fix a flaky test instead of retrying it.");
});

test("every job that checks out code does not keep the token unless it pushes", () => {
  for (const { file, text } of workflows) {
    for (const [name, block] of Object.entries(jobs(text))) {
      for (const step of steps(block)) {
        if (!/uses: actions\/checkout@/.test(step)) continue;
        if (/persist-credentials: true/.test(step)) {
          assert.ok(canWrite(block), `${file} ${name} keeps checkout credentials but never writes`);
        }
      }
    }
  }
});

const triggers = (text) =>
  new Set([...(/^on:\s*\n((?:[ #].*\n|\n)*)/m.exec(text)?.[1] ?? "").matchAll(/^  ([a-z_]+):/gm)].map((m) => m[1]));
const holdsCredentials = (block) => /^ {4}environment:/m.test(block) || /secrets[.[(]|toJSON\(secrets\)/.test(block);

for (const { file, text } of workflows) {
  const on = triggers(text);

  if (on.has("pull_request")) {
    test(`${file}: a pull_request workflow holds no credentials`, () => {
      for (const [name, block] of Object.entries(jobs(text))) {
        assert.ok(
          !holdsCredentials(block),
          `${name} runs on pull_request, where the PR controls this workflow file and every script it runs, ` +
            `yet it uses an environment or secrets. Deploy from a workflow_run or main-only workflow that ` +
            `downloads CI's artifact instead (see .github/workflows/preview.yml).`,
        );
      }
    });
  }

  test(`${file}: only credential-free pull_request jobs may pick a runner by expression`, () => {
    for (const [name, block] of Object.entries(jobs(text))) {
      const runsOn = /^ {4}runs-on:\s*(.+)$/m.exec(header(block))?.[1] ?? "";
      if (!runsOn.includes("${{")) continue;
      const prOnly = /^\$\{\{\s*github\.event_name == 'pull_request' &&/.test(runsOn);
      assert.ok(
        prOnly && !holdsCredentials(block),
        `${name}: runs-on picks a runner by expression, but the job ` +
          (holdsCredentials(block) ? "holds credentials" : `also runs on ${[...on].join(", ")}`) +
          `. A self-hosted pool also runs PR code, so use ubuntu-24.04 here; route only ` +
          `"github.event_name == 'pull_request' && ..." jobs with no secrets to the pool.`,
      );
    }
  });
}

test("no workflow pushes to main, where changes land through reviewed pull requests", () => {
  for (const { file, text } of workflows) {
    assert.doesNotMatch(text, /git push[^\n]*\bmain\b/, `${file} pushes to main`);
  }
});

const PERM_LEVEL = { none: 0, read: 1, write: 2 };
const RELEASE_REST_PERMS = {
  "repos.compareCommitsWithBasehead": ["contents", "read"],
  "repos.getCombinedStatusForRef": ["statuses", "read"],
  "repos.getCommit": ["contents", "read"],
};
const isGithubToken = (v) => /^\$\{\{\s*(?:github\.token|secrets\.GITHUB_TOKEN)\s*\}\}$/.test(v.trim());
const yamlField = (block, indent, key) =>
  new RegExp(`^ {${indent}}${key}:[ \\t]*([^#\\r\\n]+)`, "m").exec(block)?.[1]?.trim().replace(/^['"]|['"]$/g, "") ?? null;
const stepSection = (step, key) =>
  new RegExp(`^ {8}${key}:[ \\t]*\\r?\\n((?: {10}.*(?:\\r?\\n|$)|[ \\t]*\\r?\\n)*)`, "m").exec(step)?.[1] ?? "";
const stepRun = (step) =>
  /^(?: {8})?run:[ \t]*[|>][-+]?[ \t]*\r?\n((?: {10}.*(?:\r?\n|$)|[ \t]*(?:\r?\n|$))*)/m.exec(step)?.[1] ??
  /^(?: {8})?run:[ \t]*(.+)$/m.exec(step)?.[1] ??
  "";

function parsePermissions(block, indent) {
  const line = new RegExp(`^ {${indent}}permissions:[ \\t]*([^#\\r\\n]*)(?:#[^\\r\\n]*)?`, "m").exec(block);
  if (!line) return null;
  const inline = line[1].trim();
  if (inline === "read-all" || inline === "write-all") return { "*": inline.slice(0, -4) };
  let entries;
  if (inline) {
    assert.ok(inline.startsWith("{") && inline.endsWith("}"), `Unsupported permissions syntax: ${inline}`);
    entries = inline.slice(1, -1).split(",").filter((e) => e.trim());
  } else {
    const rest = block.slice(line.index + line[0].length);
    entries = (new RegExp(`^(?:\\r?\\n {${indent + 2}}[^\\r\\n]*)*`).exec(rest)?.[0] ?? "").split(/\r?\n/).filter(Boolean);
  }
  const perms = {};
  for (const entry of entries) {
    const m = /^\s*['"]?([\w-]+)['"]?\s*:\s*['"]?(read|write|none)['"]?\s*(?:#.*)?$/.exec(entry);
    assert.ok(m, `Unsupported permission entry: ${entry.trim()}`);
    if (m[2] !== "none") perms[m[1]] = m[2];
  }
  return perms;
}

const effectivePermissions = (workflowText, jobBlock) =>
  parsePermissions(header(jobBlock), 4) ?? parsePermissions(workflowText.split(/^jobs:\r?\n/m)[0], 0) ?? {};

function stepScripts(code) {
  const paths = new Set([
    ...[...code.matchAll(/require\(\s*["'](?:\.\/)?(\.github\/scripts\/[\w.-]+\.cjs)["']\s*\)/g)].map((m) => m[1]),
    ...[...code.matchAll(/\bnode\s+(?:\.\/)?(\.github\/scripts\/[\w.-]+\.cjs)\b/g)].map((m) => m[1]),
  ]);
  return [...paths].map((p) => [p, readFileSync(join(__dirname, "..", "..", p), "utf8").replace(/^\s*\/\/.*$/gm, "")]);
}

function releaseJobRequirements(jobBlock) {
  const required = new Map();
  const errors = [];
  const need = (scope, level, call) => {
    const entry = required.get(scope) ?? { level: "none", calls: new Set() };
    if (PERM_LEVEL[level] > PERM_LEVEL[entry.level]) entry.level = level;
    entry.calls.add(call);
    required.set(scope, entry);
  };
  const jobEnv = /^ {4}env:[ \t]*\r?\n((?: {6}.*(?:\r?\n|$))*)/m.exec(header(jobBlock))?.[1] ?? "";
  let checkoutPersistsGithubToken = false;

  for (const step of steps(jobBlock)) {
    const withBlock = stepSection(step, "with");
    const envBlock = stepSection(step, "env");
    const uses = /^(?: {8})?uses:[ \t]*([^\s#]+)/m.exec(step)?.[1] ?? "";

    if (uses.startsWith("actions/checkout@")) {
      const token = yamlField(withBlock, 10, "token");
      const usesDefault = token === null || isGithubToken(token);
      checkoutPersistsGithubToken = usesDefault && yamlField(withBlock, 10, "persist-credentials") !== "false";
      if (usesDefault) need("contents", "read", "actions/checkout");
      continue;
    }
    if (uses.startsWith("softprops/action-gh-release@")) {
      const token = yamlField(withBlock, 10, "token");
      if (token === null || isGithubToken(token)) need("contents", "write", "softprops/action-gh-release");
      continue;
    }
    if (uses.startsWith("actions/github-script@")) {
      const token = yamlField(withBlock, 10, "github-token");
      if (token !== null && !isGithubToken(token)) continue;
      const inline = withBlock.replace(/^\s*\/\/.*$/gm, "");
      for (const [source, code] of [["inline script", inline], ...stepScripts(inline)]) {
        for (const [, ns, fn] of code.matchAll(/\bgithub\.rest\.([a-z_]+)\.([a-zA-Z0-9_]+)\s*\(/g)) {
          const perm = RELEASE_REST_PERMS[`${ns}.${fn}`];
          if (!perm) errors.push(`unmapped github.rest.${ns}.${fn} in ${source}`);
          else need(perm[0], perm[1], `github.rest.${ns}.${fn} (${source})`);
        }
        if (/\bgithub\.graphql\s*\(/.test(code)) {
          if (/\bmutation\b/.test(code)) errors.push(`unmapped github.graphql mutation in ${source}`);
          else need("contents", "read", `github.graphql (${source})`);
        }
      }
      continue;
    }

    const runCode = stepRun(step);
    if (!runCode) continue;
    const ghToken =
      yamlField(envBlock, 10, "GH_TOKEN") ??
      yamlField(envBlock, 10, "GITHUB_TOKEN") ??
      yamlField(jobEnv, 6, "GH_TOKEN") ??
      yamlField(jobEnv, 6, "GITHUB_TOKEN");
    const ghUsesDefault = ghToken !== null && isGithubToken(ghToken);

    for (const [source, code] of [["inline script", runCode], ...stepScripts(runCode)]) {
      if (ghUsesDefault) {
        if (/\bgh\s+release\s+edit\b/.test(code)) need("contents", "write", `gh release edit (${source})`);
        if (/\bgh\s+pr\s+create\b/.test(code) || (/["']gh["']/.test(code) && /["']pr["']\s*,\s*["']create["']/.test(code))) {
          need("pull-requests", "write", `gh pr create (${source})`);
        }
        if (/\bgh\s+pr\s+list\b/.test(code) || (/["']gh["']/.test(code) && /["']pr["']\s*,\s*["']list["']/.test(code))) {
          need("pull-requests", "read", `gh pr list (${source})`);
        }
      }
      if (checkoutPersistsGithubToken && /\bgit\s+push\b|\bgit\(\s*["']push["']/.test(code)) {
        need("contents", "write", `git push (${source})`);
      }
    }
  }
  return { required, errors };
}

function checkReleasePermissions(workflowText) {
  const errors = [];
  for (const [jobName, jobBlock] of Object.entries(jobs(workflowText))) {
    const granted = effectivePermissions(workflowText, jobBlock);
    const { required, errors: jobErrors } = releaseJobRequirements(jobBlock);
    errors.push(...jobErrors.map((err) => `${jobName}: ${err}`));
    for (const [scope, { level, calls }] of required) {
      const have = "*" in granted ? granted["*"] : (granted[scope] ?? "none");
      if (PERM_LEVEL[have] < PERM_LEVEL[level]) {
        errors.push(`${jobName}: missing ${scope}: ${level} (granted ${have}; needed by ${[...calls].join(", ")})`);
      }
    }
    for (const [scope, level] of Object.entries(granted)) {
      if (scope === "*") {
        errors.push(`${jobName}: broad permissions ${level}-all is not allowed`);
        continue;
      }
      const needLevel = required.get(scope)?.level ?? "none";
      if (PERM_LEVEL[level] > PERM_LEVEL[needLevel]) errors.push(`${jobName}: excess ${scope}: ${level} (needs ${needLevel})`);
    }
  }
  return errors;
}

test("release.yml: each job grants only the GITHUB_TOKEN permissions its calls need", () => {
  const { text } = workflows.find((w) => w.file === "release.yml");
  assert.deepEqual(checkReleasePermissions(text), []);
});

test("release.yml: lowering or removing any needed permission fails, and custom tokens are not charged to GITHUB_TOKEN", () => {
  const { text } = workflows.find((w) => w.file === "release.yml");
  const allJobs = jobs(text);
  let checkedGrants = 0;

  for (const [jobName, jobBlock] of Object.entries(allJobs)) {
    for (const [scope, { level }] of releaseJobRequirements(jobBlock).required) {
      checkedGrants += 1;
      for (const lowered of level === "write" ? ["read", "none"] : ["none"]) {
        const replaced = jobBlock.replace(new RegExp(`^( {6}${scope}:[ \\t]*)${level}$`, "m"), `$1${lowered}`);
        assert.notEqual(replaced, jobBlock, `${jobName} did not declare ${scope}: ${level}`);
        assert.ok(
          checkReleasePermissions(text.replace(jobBlock, replaced)).some((e) => e.includes(`${jobName}: missing ${scope}: ${level}`)),
          `${jobName} lowering ${scope} to ${lowered} did not fail`,
        );
      }
      const removed = jobBlock
        .replace(new RegExp(`^ {6}${scope}:[ \\t]*${level}\\r?\\n`, "m"), "")
        .replace(/^ {4}permissions:\r?\n(?! {6})/m, "");
      assert.notEqual(removed, jobBlock, `${jobName} could not remove ${scope}: ${level}`);
      assert.ok(
        checkReleasePermissions(text.replace(jobBlock, removed)).some((e) => e.includes(`${jobName}: missing ${scope}: ${level}`)),
        `${jobName} removing ${scope}: ${level} did not fail`,
      );
    }
  }
  assert.ok(checkedGrants >= 6, `expected at least 6 checked grants across release.yml, got ${checkedGrants}`);

  const flowStyle = text.replace(
    /^ {4}permissions:\n {6}contents: read\n {6}statuses: read/m,
    '    permissions: { contents: "read", statuses: "read" }',
  );
  assert.notEqual(flowStyle, text);
  assert.deepEqual(checkReleasePermissions(flowStyle), []);

  const jobReplacesWorkflow = text
    .replace(/^permissions: \{\}/m, "permissions:\n  contents: read")
    .replace(/^ {4}permissions:\n {6}contents: read\n {6}statuses: read/m, "    permissions:\n      statuses: read");
  assert.notEqual(jobReplacesWorkflow, text);
  assert.ok(checkReleasePermissions(jobReplacesWorkflow).some((e) => e.includes("resolve_commit: missing contents: read")));
  assert.ok(checkReleasePermissions(jobReplacesWorkflow).some((e) => e.includes("announce_discord: excess contents: read")));

  const customTokenFinalize = allJobs.finalize
    .replace(/^ {8}with:\n {10}ref: main/m, "        with:\n          token: ${{ steps.app.outputs.token }}\n          ref: main")
    .replace("GH_TOKEN: ${{ github.token }}", "GH_TOKEN: ${{ steps.app.outputs.token }}")
    .replace(/^ {4}permissions:\n {6}contents: write\n {6}pull-requests: write/m, "    permissions: {}");
  assert.notEqual(customTokenFinalize, allJobs.finalize);
  assert.deepEqual(checkReleasePermissions(text.replace(allJobs.finalize, customTokenFinalize)), []);

  const customTokenScript = allJobs.resolve_commit
    .replace(/^ {8}with:\n {10}retries: 3/m, "        with:\n          github-token: ${{ steps.app.outputs.token }}\n          retries: 3")
    .replace(/^ {6}statuses: read\n/m, "");
  assert.notEqual(customTokenScript, allJobs.resolve_commit);
  assert.deepEqual(checkReleasePermissions(text.replace(allJobs.resolve_commit, customTokenScript)), []);

  const unmappedCall = allJobs.resolve_commit.replace(
    "await resolveReleaseCommit(",
    "await github.rest.issues.createComment({});\n            await resolveReleaseCommit(",
  );
  assert.notEqual(unmappedCall, allJobs.resolve_commit);
  assert.ok(
    checkReleasePermissions(text.replace(allJobs.resolve_commit, unmappedCall)).some((e) =>
      e.includes("resolve_commit: unmapped github.rest.issues.createComment"),
    ),
  );
});
