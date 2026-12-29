const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { delimiter, join } = require("node:path");
const { test } = require("node:test");

const ROOT = join(__dirname, "..", "..");
const REPO = "TogetherWeOwn/riaklo";
const SHA = "a".repeat(40);
const OTHER_SHA = "b".repeat(40);
const MAIN_SHA = "c".repeat(40);

const FAKE_GH = `#!/usr/bin/env node
const { spawnSync } = require("node:child_process");
const { readFileSync } = require("node:fs");

const state = JSON.parse(readFileSync(process.env.FAKE_GH_STATE, "utf8"));
const args = process.argv.slice(2);
const fail = (msg) => { process.stderr.write(msg + "\\n"); process.exit(1); };

function emit(value, jqFilter) {
  if (jqFilter === null) {
    process.stdout.write(JSON.stringify(value) + "\\n");
    return;
  }
  const res = spawnSync("jq", ["-r", jqFilter], { input: JSON.stringify(value), encoding: "utf8" });
  if (res.status !== 0) fail(res.stderr || "jq failed");
  process.stdout.write(res.stdout);
}

function currentPullRequests(run) {
  if (Array.isArray(run.pullRequests)) return run.pullRequests.map((number) => ({ number }));
  if (run.event !== "pull_request") return [];
  return Object.values(state.pulls)
    .filter((pr) => pr.state === "OPEN" && pr.headRepo === run.headRepo && pr.headBranch === run.headBranch)
    .sort((a, b) => a.number - b.number)
    .map((pr) => ({ number: pr.number }));
}

const formatRun = (run) => ({
  id: run.id,
  path: run.path ?? ".github/workflows/ci.yml",
  event: run.event ?? "pull_request",
  status: run.status ?? "completed",
  conclusion: run.conclusion ?? "success",
  head_sha: run.headSha,
  head_branch: run.headBranch,
  head_repository: { full_name: run.headRepo },
  pull_requests: currentPullRequests(run),
});

// GitHub leaves out what a query does not ask for, so a query that misses one of these is refused.
const NEEDED_FIELDS = [
  "state",
  "headRefOid",
  "labels.nodes.name",
  "timelineItems.nodes.__typename",
  "timelineItems.nodes.LabeledEvent.actor.login",
  "timelineItems.nodes.LabeledEvent.label.name",
  "timelineItems.nodes.UnlabeledEvent.label.name",
];

function queriedFields(query) {
  const paths = new Set();
  const parents = [];
  let last = "";
  for (const token of query.replace(/\\([^)]*\\)/g, "").match(/\\w+|[{}]/g) ?? []) {
    if (token === "{") parents.push(last);
    else if (token === "}") parents.pop();
    else if (token !== "on") paths.add([...parents, (last = token)].join("."));
  }
  return paths;
}

if (args[0] === "pr" && args[1] === "view") {
  let prNumber = null;
  let repo = null;
  for (let i = 2; i < args.length; i += 1) {
    if (args[i] === "--repo") repo = args[++i];
    else if (args[i] === "--json") i += 1;
    else if (!args[i].startsWith("-") && prNumber === null) prNumber = Number(args[i]);
  }
  if (repo && repo !== state.repo) fail("Unexpected repo in pr view: " + repo);
  const pr = state.pulls[String(prNumber)] ?? fail("PR not found: " + prNumber);
  emit({ state: pr.state, labels: pr.labels.map((name) => ({ name })), headRefOid: pr.headSha }, null);
  process.exit(0);
}

if (args[0] !== "api") fail("Unhandled gh command: " + args.join(" "));

let jqFilter = null;
let endpoint = null;
const fields = {};
for (let i = 1; i < args.length; i += 1) {
  const arg = args[i];
  if (arg === "--jq") jqFilter = args[++i];
  else if (arg === "-f" || arg === "-F") {
    const pair = args[++i];
    const eq = pair.indexOf("=");
    fields[pair.slice(0, eq)] = pair.slice(eq + 1);
  } else if (arg === "--method") i += 1;
  else if (!arg.startsWith("-") && endpoint === null) endpoint = arg;
}

if (endpoint === "graphql") {
  const repo = fields.owner + "/" + fields.name;
  if (repo !== state.repo) fail("Unexpected GraphQL repo: " + repo);
  const pr = state.pulls[String(fields.number)] ?? fail("GraphQL PR not found: " + fields.number);
  const query = (fields.query ?? "").replace(/#.*/g, "");
  const queried = queriedFields(query);
  const missing = NEEDED_FIELDS.filter((field) => !queried.has("query.repository.pullRequest." + field));
  if (missing.length > 0) fail("GraphQL query does not ask for: " + missing.join(", "));
  const itemTypes = /itemTypes:\\s*\\[([^\\]]*)\\]/.exec(query)?.[1].match(/\\w+/g);
  const typeOf = (event) => event.__typename.replace(/Event$/, "").toUpperCase() + "_EVENT";
  emit(
    {
      data: {
        repository: {
          pullRequest: {
            state: pr.state,
            headRefOid: pr.headSha,
            labels: { nodes: pr.labels.map((name) => ({ name })) },
            timelineItems: { nodes: pr.timeline.filter((event) => !itemTypes || itemTypes.includes(typeOf(event))) },
          },
        },
      },
    },
    jqFilter,
  );
  process.exit(0);
}

const parsed = new URL(endpoint, "https://api.github.local/");
const prefix = "/repos/" + state.repo + "/";
if (!parsed.pathname.startsWith(prefix)) fail("Unexpected repo endpoint: " + endpoint);
const route = parsed.pathname.slice(prefix.length);

let m = /^actions\\/workflows\\/([^/]+)\\/runs$/.exec(route);
if (m) {
  const workflowPath = ".github/workflows/" + m[1];
  const headSha = parsed.searchParams.get("head_sha");
  const event = parsed.searchParams.get("event");
  const status = parsed.searchParams.get("status");
  const runs = state.runs.map(formatRun).filter((run) =>
    run.path === workflowPath &&
    (!headSha || run.head_sha === headSha) &&
    (!event || run.event === event) &&
    (!status || run.status === status || run.conclusion === status),
  ).sort((a, b) => b.id - a.id); // GitHub lists the newest run first.
  emit({ total_count: runs.length, workflow_runs: runs }, jqFilter);
  process.exit(0);
}

m = /^actions\\/runs\\/([0-9]+)$/.exec(route);
if (m) {
  const run = state.runs.find((item) => item.id === Number(m[1])) ?? fail("Run not found: " + m[1]);
  emit(formatRun(run), jqFilter);
  process.exit(0);
}

m = /^actions\\/runs\\/([0-9]+)\\/artifacts$/.exec(route);
if (m) {
  const run = state.runs.find((item) => item.id === Number(m[1])) ?? fail("Run artifacts not found: " + m[1]);
  const wanted = parsed.searchParams.get("name");
  const artifacts = (run.artifacts ?? [])
    .filter((a) => !wanted || a.name === wanted)
    .map((a) => ({ name: a.name, expired: Boolean(a.expired) }));
  emit({ total_count: artifacts.length, artifacts }, jqFilter);
  process.exit(0);
}

m = /^pulls\\/([0-9]+)$/.exec(route);
if (m) {
  const pr = state.pulls[m[1]] ?? fail("REST PR not found: " + m[1]);
  emit(
    {
      number: pr.number,
      state: pr.state === "OPEN" ? "open" : "closed",
      head: { sha: pr.headSha, ref: pr.headBranch, repo: { full_name: pr.headRepo } },
      base: { ref: pr.baseRef ?? "main" },
    },
    jqFilter,
  );
  process.exit(0);
}

fail("Unhandled gh api route: " + endpoint);
`;

const indentOf = (line) => line.length - line.trimStart().length;
const isBlankOrComment = (line) => line.trim() === "" || line.trimStart().startsWith("#");

function unquote(raw) {
  let quote = null;
  let end = raw.length;
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i];
    if (quote) {
      if (ch === quote) quote = null;
    } else if (ch === "'" || ch === '"') {
      quote = ch;
    } else if (ch === "#" && (i === 0 || raw[i - 1] === " ")) {
      end = i;
      break;
    }
  }
  const value = raw.slice(0, end).trim();
  return (value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))
    ? value.slice(1, -1)
    : value;
}

function readBlockScalar(lines, start, minIndent, folded) {
  const body = [];
  let i = start;
  for (; i < lines.length; i += 1) {
    if (lines[i].trim() !== "" && indentOf(lines[i]) <= minIndent) break;
    body.push(lines[i]);
  }
  const cut = body.filter((line) => line.trim() !== "").reduce((min, line) => Math.min(min, indentOf(line)), Infinity);
  const trimmed = body.map((line) => (line.trim() === "" ? "" : line.slice(cut)));
  while (trimmed.length > 0 && trimmed[trimmed.length - 1] === "") trimmed.pop();
  return {
    value: folded ? trimmed.map((line) => line.trim()).join(" ") : trimmed.join("\n") + "\n",
    next: i,
  };
}

function readMapping(lines, start, mapIndent) {
  const map = {};
  let i = start;
  while (i < lines.length) {
    if (isBlankOrComment(lines[i])) {
      i += 1;
      continue;
    }
    if (indentOf(lines[i]) < mapIndent) break;
    const match = /^([A-Za-z0-9_-]+):(?:\s*(.*))?$/.exec(lines[i].slice(mapIndent));
    if (!match) {
      i += 1;
      continue;
    }
    const [, key, rest = ""] = match;
    const trimmed = rest.trim();
    if (/^[|>][+-]?$/.test(trimmed)) {
      const block = readBlockScalar(lines, i + 1, mapIndent, trimmed.startsWith(">"));
      map[key] = block.value;
      i = block.next;
    } else if (trimmed === "") {
      let next = i + 1;
      while (next < lines.length && isBlankOrComment(lines[next])) next += 1;
      if (next < lines.length && indentOf(lines[next]) > mapIndent && !lines[next].trimStart().startsWith("- ")) {
        const nested = readMapping(lines, next, indentOf(lines[next]));
        map[key] = nested.map;
        i = nested.next;
      } else {
        map[key] = "";
        i += 1;
      }
    } else {
      map[key] = unquote(rest);
      i += 1;
    }
  }
  return { map, next: i };
}

function parseWorkflow(file) {
  const lines = readFileSync(join(ROOT, ".github", "workflows", file), "utf8").split(/\r?\n/);
  let i = lines.findIndex((line) => /^jobs:\s*$/.test(line)) + 1;
  assert.ok(i > 0, `${file} has no jobs section`);

  const jobs = {};
  while (i < lines.length) {
    if (isBlankOrComment(lines[i])) {
      i += 1;
      continue;
    }
    if (!lines[i].startsWith("  ")) break;
    const jobMatch = /^  ([A-Za-z0-9_-]+):\s*$/.exec(lines[i]);
    if (!jobMatch) {
      i += 1;
      continue;
    }
    const job = { if: null, env: {}, steps: [] };
    jobs[jobMatch[1]] = job;
    i += 1;

    while (i < lines.length) {
      if (isBlankOrComment(lines[i])) {
        i += 1;
        continue;
      }
      if (/^  [A-Za-z0-9_-]+:\s*$/.test(lines[i]) || !lines[i].startsWith("  ")) break;
      const ifMatch = /^    if:\s*(.*)$/.exec(lines[i]);
      if (ifMatch) {
        const rest = ifMatch[1].trim();
        if (/^[|>][+-]?$/.test(rest)) {
          const block = readBlockScalar(lines, i + 1, 4, rest.startsWith(">"));
          job.if = block.value;
          i = block.next;
        } else {
          job.if = unquote(rest);
          i += 1;
        }
      } else if (/^    env:\s*$/.test(lines[i])) {
        const parsed = readMapping(lines, i + 1, 6);
        job.env = parsed.map;
        i = parsed.next;
      } else if (/^    steps:\s*$/.test(lines[i])) {
        i += 1;
        while (i < lines.length) {
          if (isBlankOrComment(lines[i])) {
            i += 1;
            continue;
          }
          if (indentOf(lines[i]) < 6) break;
          if (!lines[i].startsWith("      - ")) {
            i += 1;
            continue;
          }
          const block = ["        " + lines[i++].slice(8)];
          while (i < lines.length) {
            if (!isBlankOrComment(lines[i]) && (indentOf(lines[i]) < 8 || lines[i].startsWith("      - "))) break;
            block.push(lines[i++]);
          }
          job.steps.push(readMapping(block, 0, 8).map);
        }
      } else {
        i += 1;
      }
    }
  }
  return jobs;
}

function evalExpr(expr, context) {
  const tokens = [];
  const tokenRe = /\s+|&&|\|\||==|!=|[()!]|'[^']*'|[^\s()&|=!]+/gy;
  let lastIndex = 0;
  while (lastIndex < expr.length) {
    tokenRe.lastIndex = lastIndex;
    const match = tokenRe.exec(expr);
    assert.ok(match, `Unsupported token at offset ${lastIndex} in expression: ${expr}`);
    lastIndex = tokenRe.lastIndex;
    if (!/^\s+$/.test(match[0])) tokens.push(match[0]);
  }
  let pos = 0;

  const lookup = (path) =>
    path
      .replace(/\[(\d+)\]/g, ".$1")
      .split(".")
      .reduce((cur, key) => (cur !== null && cur !== undefined && key in cur ? cur[key] : undefined), context);

  const atom = (tok) => {
    assert.notEqual(tok, undefined, `Unexpected end of expression: ${expr}`);
    if (tok === "null") return null;
    if (tok === "true") return true;
    if (tok === "false") return false;
    if (tok.startsWith("'") && tok.endsWith("'")) return tok.slice(1, -1);
    if (/^\d+$/.test(tok)) return Number(tok);
    return lookup(tok);
  };

  function parseOr() {
    let left = parseAnd();
    while (tokens[pos] === "||") {
      pos += 1;
      const right = parseAnd();
      left = left || right;
    }
    return left;
  }
  function parseAnd() {
    let left = parseEq();
    while (tokens[pos] === "&&") {
      pos += 1;
      const right = parseEq();
      left = left && right;
    }
    return left;
  }
  function parseEq() {
    let left = parsePrimary();
    while (tokens[pos] === "==" || tokens[pos] === "!=") {
      const op = tokens[pos++];
      const right = parsePrimary();
      const norm = (v) => (v === undefined ? null : v);
      left = op === "==" ? norm(left) === norm(right) : norm(left) !== norm(right);
    }
    return left;
  }
  function parsePrimary() {
    if (tokens[pos] === "!") {
      pos += 1;
      return !parsePrimary();
    }
    if (tokens[pos] === "(") {
      pos += 1;
      const value = parseOr();
      assert.equal(tokens[pos++], ")", `Unclosed parenthesis in expression: ${expr}`);
      return value;
    }
    return atom(tokens[pos++]);
  }

  const value = parseOr();
  assert.equal(pos, tokens.length, `Unexpected token "${tokens[pos]}" in expression: ${expr}`);
  return value;
}

const interpolate = (template, context) =>
  String(template).replace(/\$\{\{([\s\S]*?)\}\}/g, (_, inner) => {
    const value = evalExpr(inner.trim(), context);
    return value === null || value === undefined ? "" : String(value);
  });

function parseGithubOutput(text) {
  const outputs = {};
  for (const line of text.split(/\r?\n/)) {
    if (!line) continue;
    const eq = line.indexOf("=");
    assert.notEqual(eq, -1, `Malformed GITHUB_OUTPUT line: ${line}`);
    outputs[line.slice(0, eq)] = line.slice(eq + 1);
  }
  return outputs;
}

const ciJobs = parseWorkflow("ci.yml");
const previewJobs = parseWorkflow("preview.yml");
const testSiteJobs = parseWorkflow("test-site.yml");

const ciPrUploadStep = ciJobs.web.steps.find(
  (step) => step.name === "Upload the test-site bundle" && String(step.uses ?? "").startsWith("actions/upload-artifact@"),
);
const ciMainUploadStep = ciJobs.web.steps.find(
  (step) => step.name === "Upload the deployable web build" && String(step.uses ?? "").startsWith("actions/upload-artifact@"),
);
const previewGateStep = previewJobs.gate.steps.find((step) => step.id === "gate");
const previewResolveStep = previewJobs.deploy_preview.steps.find((step) => step.id === "resolve");
const previewDownloadStep = previewJobs.deploy_preview.steps.find((step) =>
  String(step.uses ?? "").startsWith("actions/download-artifact@"),
);
const testSiteCandidateStep = testSiteJobs.test_site.steps.find((step) => step.id === "candidate");
const testSiteDownloadStep = testSiteJobs.test_site.steps.find((step) =>
  String(step.uses ?? "").startsWith("actions/download-artifact@"),
);

const added = (login, name = "preview") => ({ __typename: "LabeledEvent", actor: { login }, label: { name } });
const removed = { __typename: "UnlabeledEvent", label: { name: "preview" } };
const closed = { __typename: "ClosedEvent" };
const restored = added("github-actions");

const uploadedPrBundle = (originPr, { expired = false } = {}) => ({
  name: interpolate(ciPrUploadStep.with.name, { github: { event: { pull_request: { number: originPr } } } }),
  originPr,
  expired,
});

const uploadedMainBundle = ({ expired = false } = {}) => ({
  name: String(ciMainUploadStep.with.name),
  originPr: null,
  expired,
});

const prRun = (id, artifacts, overrides = {}) => ({
  id,
  event: "pull_request",
  headRepo: REPO,
  headBranch: "feat/shared",
  headSha: SHA,
  artifacts,
  ...overrides,
});

const pull = (number, overrides = {}) => ({
  number,
  state: "OPEN",
  headRepo: REPO,
  headBranch: "feat/shared",
  headSha: SHA,
  baseRef: "main",
  labels: ["preview"],
  timeline: [added("reviewer")],
  ...overrides,
});

function withFakeGithub(state, fn) {
  const dir = mkdtempSync(join(tmpdir(), "preview-selection-"));
  const statePath = join(dir, "state.json");
  const outputPath = join(dir, "github-output");
  try {
    writeFileSync(join(dir, "gh"), FAKE_GH);
    chmodSync(join(dir, "gh"), 0o755);
    writeFileSync(statePath, JSON.stringify({ repo: REPO, ...state }));
    writeFileSync(outputPath, "");
    return fn({ dir, statePath, outputPath });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

function runBashStep(script, env, { dir, statePath, outputPath }) {
  writeFileSync(outputPath, "");
  const res = spawnSync("bash", ["--noprofile", "--norc", "-eo", "pipefail", "-c", script], {
    cwd: ROOT,
    encoding: "utf8",
    env: {
      ...process.env,
      PATH: dir + delimiter + process.env.PATH,
      FAKE_GH_STATE: statePath,
      GITHUB_REPOSITORY: REPO,
      GITHUB_OUTPUT: outputPath,
      ...env,
    },
  });
  return {
    status: res.status,
    stdout: res.stdout,
    stderr: res.stderr,
    outputs: parseGithubOutput(readFileSync(outputPath, "utf8")),
  };
}

const resolveEnv = (envMap, context) =>
  Object.fromEntries(Object.entries(envMap ?? {}).map(([key, tpl]) => [key, interpolate(tpl, context)]));

function lookupDownload(state, runId, artifactName) {
  const run = state.runs.find((item) => item.id === Number(runId));
  return run ? (run.artifacts ?? []).find((a) => a.name === artifactName && !a.expired) ?? null : null;
}

function buildWorkflowRunEvent(state, runId) {
  const run = state.runs.find((item) => item.id === runId);
  assert.ok(run, `Missing synthetic run ${runId}`);
  const openPrs = Array.isArray(run.pullRequests)
    ? run.pullRequests.map((number) => ({ number }))
    : Object.values(state.pulls)
        .filter((pr) => pr.state === "OPEN" && pr.headRepo === run.headRepo && pr.headBranch === run.headBranch)
        .sort((a, b) => a.number - b.number)
        .map((pr) => ({ number: pr.number }));
  return {
    event_name: "workflow_run",
    repository: REPO,
    token: "synthetic-token",
    event: {
      workflow_run: {
        id: run.id,
        event: run.event ?? "pull_request",
        conclusion: run.conclusion ?? "success",
        head_sha: run.headSha,
        head_repository: { full_name: run.headRepo },
        pull_requests: openPrs,
      },
    },
  };
}

function buildLabeledEvent(state, prNumber, labelName = "preview") {
  const pr = state.pulls[String(prNumber)];
  assert.ok(pr, `Missing synthetic PR ${prNumber}`);
  return {
    event_name: "pull_request_target",
    repository: REPO,
    token: "synthetic-token",
    event: {
      label: { name: labelName },
      pull_request: {
        number: pr.number,
        head: { sha: pr.headSha, repo: { full_name: pr.headRepo } },
      },
    },
  };
}

function runPreviewWorkflow(state, githubContext, { bypassGate = false } = {}) {
  return withFakeGithub(state, (sandbox) => {
    const context = { github: githubContext };
    const gateIfPassed = Boolean(evalExpr(previewJobs.gate.if, context));
    let gateOutputs = {};
    if (gateIfPassed) {
      const gateResult = runBashStep(previewGateStep.run, resolveEnv(previewGateStep.env, context), sandbox);
      assert.equal(gateResult.status, 0, `preview.yml gate failed: ${gateResult.stderr}`);
      gateOutputs = gateResult.outputs;
    }
    const gateCandidate = gateOutputs.candidate === "true";
    const deployJobRuns =
      gateIfPassed &&
      Boolean(
        evalExpr(previewJobs.deploy_preview.if, {
          ...context,
          needs: { gate: { outputs: gateOutputs } },
        }),
      );
    if (!deployJobRuns && !bypassGate) {
      return { gateIfPassed, gateCandidate, ranResolve: false, outputs: null, downloaded: null };
    }
    const jobEnv = resolveEnv(previewJobs.deploy_preview.env, context);
    const stepEnv = { ...jobEnv, ...resolveEnv(previewResolveStep.env, { ...context, env: jobEnv }) };
    const resolveResult = runBashStep(previewResolveStep.run, stepEnv, sandbox);
    assert.equal(resolveResult.status, 0, `preview.yml resolve failed: ${resolveResult.stderr}`);

    const dlCtx = { ...context, env: jobEnv, steps: { resolve: { outputs: resolveResult.outputs } } };
    let downloaded = null;
    if (evalExpr(previewDownloadStep.if, dlCtx)) {
      const name = interpolate(previewDownloadStep.with.name, dlCtx);
      const runId = Number(interpolate(previewDownloadStep.with["run-id"], dlCtx));
      downloaded = { runId, name, artifact: lookupDownload(state, runId, name) };
    }
    return { gateIfPassed, gateCandidate, ranResolve: true, outputs: resolveResult.outputs, downloaded };
  });
}

function runTestSiteWorkflow(state, { lane, testRun, githubSha = MAIN_SHA, githubRef = "refs/heads/main" }) {
  return withFakeGithub(state, (sandbox) => {
    const inputs = { lane, test_run: String(testRun) };
    const context = { github: { repository: REPO, ref: githubRef, token: "synthetic-token" }, inputs };
    const jobIfPassed = Boolean(evalExpr(testSiteJobs.test_site.if, context));
    if (!jobIfPassed) {
      return { jobIfPassed, status: null, stdout: "", stderr: "", outputs: null, downloaded: null };
    }
    const stepEnv = resolveEnv(testSiteCandidateStep.env, context);
    const result = runBashStep(testSiteCandidateStep.run, { ...stepEnv, GITHUB_SHA: githubSha }, sandbox);
    let downloaded = null;
    if (result.status === 0) {
      const dlCtx = { ...context, steps: { candidate: { outputs: result.outputs } } };
      const name = interpolate(testSiteDownloadStep.with.name, dlCtx);
      const runId = Number(interpolate(testSiteDownloadStep.with["run-id"], dlCtx));
      downloaded = { runId, name, artifact: lookupDownload(state, runId, name) };
    }
    return { jobIfPassed, ...result, downloaded };
  });
}

function reusedBranchState({
  pr7 = {},
  includePr7Run = true,
  pr7BundleExpired = false,
  extraRuns = [],
  extraPulls = {},
} = {}) {
  const runs = [prRun(102, [uploadedPrBundle(9)])];
  if (includePr7Run) runs.push(prRun(101, [uploadedPrBundle(7, { expired: pr7BundleExpired })]));
  runs.push(...extraRuns);
  return {
    pulls: {
      9: pull(9, { state: "CLOSED", labels: [], timeline: [closed] }),
      7: pull(7, pr7),
      ...extraPulls,
    },
    runs,
  };
}

test("workflow contract: CI uploads and preview/test-site workflows download PR-scoped bundles", () => {
  assert.ok(ciPrUploadStep, "ci.yml is missing Upload the test-site bundle");
  assert.match(
    String(ciPrUploadStep.with.name),
    /\$\{\{\s*github\.event\.pull_request\.number\s*\}\}/,
    "ci.yml Upload the test-site bundle must include github.event.pull_request.number in with.name so two PRs sharing a branch and SHA cannot reuse each other's build.",
  );

  assert.ok(previewDownloadStep, "preview.yml is missing actions/download-artifact");
  assert.equal(
    previewDownloadStep.if,
    "steps.resolve.outputs.skip != 'true'",
    "preview.yml download step must be guarded by steps.resolve.outputs.skip != 'true'.",
  );
  assert.equal(
    previewDownloadStep.with["run-id"],
    "${{ steps.resolve.outputs.run_id }}",
    "preview.yml download step must download from steps.resolve.outputs.run_id.",
  );
  assert.equal(
    interpolate(previewDownloadStep.with.name, { env: { PR_NUMBER: "7" } }),
    uploadedPrBundle(7).name,
    "preview.yml download artifact name must match ci.yml Upload the test-site bundle for env.PR_NUMBER.",
  );

  assert.ok(testSiteDownloadStep, "test-site.yml is missing actions/download-artifact");
  assert.equal(
    testSiteDownloadStep.with.name,
    "${{ steps.candidate.outputs.artifact }}",
    "test-site.yml download step must use steps.candidate.outputs.artifact.",
  );
  assert.equal(
    testSiteDownloadStep.with["run-id"],
    "${{ inputs.test_run }}",
    "test-site.yml download step must download from inputs.test_run.",
  );
});

test("preview.yml labeled: skips closed PR 9's newer run 102 and selects open PR 7's run 101", () => {
  const state = reusedBranchState();
  const res = runPreviewWorkflow(state, buildLabeledEvent(state, 7));

  assert.equal(res.gateCandidate, true);
  assert.equal(res.outputs.skip, "false");
  assert.equal(res.outputs.run_id, "101");
  assert.equal(res.downloaded.runId, 101);
  assert.equal(res.downloaded.artifact.originPr, 7);
});

test("preview.yml labeled: skips when only closed PR 9's run 102 exists for the shared branch and SHA", () => {
  const state = reusedBranchState({ includePr7Run: false });
  const res = runPreviewWorkflow(state, buildLabeledEvent(state, 7));

  assert.equal(res.gateCandidate, true);
  assert.equal(res.outputs.skip, "true");
  assert.equal(res.outputs.gone, undefined);
  assert.equal(res.downloaded, null);
});

test("preview.yml late workflow_run: closed PR 9's run 102 never deploys for PR 7 and falls back to PR 7's run 101", () => {
  const state = reusedBranchState();
  const res = runPreviewWorkflow(state, buildWorkflowRunEvent(state, 102));

  assert.equal(res.gateCandidate, true);
  assert.equal(res.outputs.skip, "false");
  assert.equal(res.outputs.run_id, "101");
  assert.equal(res.downloaded.runId, 101);
  assert.equal(res.downloaded.artifact.originPr, 7);
});

test("preview.yml late workflow_run: closed PR 9's run 102 skips when PR 7 has no build yet", () => {
  const state = reusedBranchState({ includePr7Run: false });
  const res = runPreviewWorkflow(state, buildWorkflowRunEvent(state, 102));

  assert.equal(res.gateCandidate, true);
  assert.equal(res.outputs.skip, "true");
  assert.equal(res.outputs.gone, undefined);
  assert.equal(res.downloaded, null);
});

test("preview.yml workflow_run: PR 7's own run 101 deploys even when closed PR 9's run 102 is newer", () => {
  const state = reusedBranchState();
  const res = runPreviewWorkflow(state, buildWorkflowRunEvent(state, 101));

  assert.equal(res.gateCandidate, true);
  assert.equal(res.outputs.skip, "false");
  assert.equal(res.outputs.run_id, "101");
  assert.equal(res.downloaded.artifact.originPr, 7);
});

test("preview.yml #101 interaction: reopened PR 7 with stale preview label tears down on late CI of closed PR 9 or PR 7", () => {
  for (const [label, timeline, triggeringRun] of [
    ["stale label after close + late closed PR run 102", [added("reviewer"), closed], 102],
    ["stale label after close + PR 7 run 101", [added("reviewer"), closed], 101],
    ["github-actions restored label + late closed PR run 102", [added("reviewer"), removed, restored], 102],
  ]) {
    const state = reusedBranchState({ pr7: { timeline } });
    const res = runPreviewWorkflow(state, buildWorkflowRunEvent(state, triggeringRun));

    assert.equal(res.outputs.skip, "true", label);
    assert.equal(res.outputs.gone, "true", label);
    assert.equal(res.outputs.clear_label, "true", label);
    assert.equal(res.downloaded, null, label);
  }
});

test("preview.yml #101 interaction: reapplying preview after close and reopen never picks closed PR 9's run 102", () => {
  const timeline = [added("reviewer"), closed, removed, added("reviewer")];

  const withOwnBuild = reusedBranchState({ pr7: { timeline } });
  for (const event of [buildLabeledEvent(withOwnBuild, 7), buildWorkflowRunEvent(withOwnBuild, 102)]) {
    const res = runPreviewWorkflow(withOwnBuild, event);
    assert.equal(res.outputs.skip, "false");
    assert.equal(res.outputs.run_id, "101");
    assert.equal(res.downloaded.artifact.originPr, 7);
  }

  const withoutOwnBuild = reusedBranchState({ pr7: { timeline }, includePr7Run: false });
  for (const event of [buildLabeledEvent(withoutOwnBuild, 7), buildWorkflowRunEvent(withoutOwnBuild, 102)]) {
    const res = runPreviewWorkflow(withoutOwnBuild, event);
    assert.equal(res.outputs.skip, "true");
    assert.equal(res.outputs.gone, undefined);
    assert.equal(res.downloaded, null);
  }
});

test("preview.yml: skips expired PR 7 bundle instead of falling back to closed PR 9, and picks older fresh PR 7 run", () => {
  const onlyExpired = reusedBranchState({ pr7BundleExpired: true });
  assert.equal(runPreviewWorkflow(onlyExpired, buildLabeledEvent(onlyExpired, 7)).outputs.skip, "true");
  assert.equal(runPreviewWorkflow(onlyExpired, buildWorkflowRunEvent(onlyExpired, 102)).outputs.skip, "true");

  const withOlderFresh = reusedBranchState({
    pr7BundleExpired: true,
    extraRuns: [prRun(100, [uploadedPrBundle(7)])],
  });
  const res = runPreviewWorkflow(withOlderFresh, buildWorkflowRunEvent(withOlderFresh, 102));
  assert.equal(res.outputs.skip, "false");
  assert.equal(res.outputs.run_id, "100");
  assert.equal(res.downloaded.artifact.originPr, 7);
});

test("preview.yml: never deploys PR 7's build of an older commit when its newest commit has no build", () => {
  const state = reusedBranchState({
    includePr7Run: false,
    extraRuns: [prRun(100, [uploadedPrBundle(7)], { headSha: OTHER_SHA })],
  });
  for (const event of [buildLabeledEvent(state, 7), buildWorkflowRunEvent(state, 102)]) {
    const res = runPreviewWorkflow(state, event);
    assert.equal(res.gateCandidate, true);
    assert.equal(res.outputs.skip, "true");
    assert.equal(res.outputs.gone, undefined);
    assert.equal(res.downloaded, null);
  }
});

test("preview.yml: tries the triggering run first, then the newest, among PR 7's builds of one commit", () => {
  const state = reusedBranchState({ extraRuns: [prRun(106, [uploadedPrBundle(7)])] });
  for (const [label, event, runId] of [
    ["labeled, no triggering run", buildLabeledEvent(state, 7), "106"],
    ["triggered by the newest run", buildWorkflowRunEvent(state, 106), "106"],
    ["triggered by an older run", buildWorkflowRunEvent(state, 101), "101"],
  ]) {
    const res = runPreviewWorkflow(state, event);
    assert.equal(res.outputs.skip, "false", label);
    assert.equal(res.outputs.run_id, runId, label);
  }
});

test("preview.yml: refuses two open PRs on the same branch, stale head SHA, fork runs, and unnumbered legacy bundles", () => {
  const twoOpen = reusedBranchState({ extraPulls: { 8: pull(8) } });
  assert.equal(runPreviewWorkflow(twoOpen, buildWorkflowRunEvent(twoOpen, 101)).gateIfPassed, false);
  const twoOpenLabeled = runPreviewWorkflow(twoOpen, buildLabeledEvent(twoOpen, 7));
  assert.equal(twoOpenLabeled.outputs.skip, "true");
  assert.equal(twoOpenLabeled.downloaded, null);

  const movedHead = reusedBranchState({ pr7: { headSha: OTHER_SHA } });
  const staleEvent = buildWorkflowRunEvent(movedHead, 101);
  const staleGate = runPreviewWorkflow(movedHead, staleEvent);
  assert.equal(staleGate.gateCandidate, false);
  assert.equal(staleGate.ranResolve, false);
  const staleResolve = runPreviewWorkflow(movedHead, staleEvent, { bypassGate: true });
  assert.equal(staleResolve.outputs.skip, "true");
  assert.equal(staleResolve.outputs.gone, undefined);

  const forkRun = reusedBranchState({
    includePr7Run: false,
    extraRuns: [prRun(103, [uploadedPrBundle(7)], { headRepo: "fork/riaklo", pullRequests: [7] })],
  });
  assert.equal(runPreviewWorkflow(forkRun, buildWorkflowRunEvent(forkRun, 103)).gateIfPassed, false);
  assert.equal(runPreviewWorkflow(forkRun, buildLabeledEvent(forkRun, 7)).outputs.skip, "true");

  const legacy = reusedBranchState({
    includePr7Run: false,
    extraRuns: [prRun(104, [{ name: "web-test-site", originPr: 9, expired: false }])],
  });
  assert.equal(runPreviewWorkflow(legacy, buildLabeledEvent(legacy, 7)).outputs.skip, "true");
  assert.equal(runPreviewWorkflow(legacy, buildWorkflowRunEvent(legacy, 104)).outputs.skip, "true");

  const failedRun = reusedBranchState({
    includePr7Run: false,
    extraRuns: [prRun(110, [uploadedPrBundle(7)], { conclusion: "failure" })],
  });
  assert.equal(runPreviewWorkflow(failedRun, buildWorkflowRunEvent(failedRun, 110)).gateIfPassed, false);
  assert.equal(runPreviewWorkflow(failedRun, buildLabeledEvent(failedRun, 7)).outputs.skip, "true");

  const closedPrLabeled = reusedBranchState({
    extraPulls: { 9: pull(9, { state: "CLOSED", labels: ["preview"], timeline: [added("reviewer"), closed, removed, added("reviewer")] }) },
  });
  const closedEvent = buildLabeledEvent(closedPrLabeled, 9);
  const closedGate = runPreviewWorkflow(closedPrLabeled, closedEvent);
  assert.equal(closedGate.gateCandidate, false);
  assert.equal(closedGate.ranResolve, false);
  const closedResolve = runPreviewWorkflow(closedPrLabeled, closedEvent, { bypassGate: true });
  assert.equal(closedResolve.outputs.skip, "true");
  assert.equal(closedResolve.outputs.gone, "true");
  assert.equal(closedResolve.outputs.clear_label, "true");
  assert.equal(closedResolve.downloaded, null);
});

test("test-site.yml: rejects closed PR 9's run 102 for open PR 7 on pr7, custom row slug, and pr9 lanes", () => {
  const state = reusedBranchState();
  for (const lane of ["pr7", "alpha", "pr9"]) {
    const res = runTestSiteWorkflow(state, { lane, testRun: 102 });
    assert.notEqual(res.status, 0, `lane=${lane} must reject closed PR 9's run 102`);
    assert.equal(res.downloaded, null);
  }

  const noOpenPr = reusedBranchState({ pr7: { state: "CLOSED" } });
  assert.notEqual(runTestSiteWorkflow(noOpenPr, { lane: "pr9", testRun: 102 }).status, 0);
  assert.notEqual(runTestSiteWorkflow(noOpenPr, { lane: "alpha", testRun: 102 }).status, 0);

  const staleClosedAssociation = reusedBranchState({
    pr7: { state: "CLOSED" },
    extraRuns: [prRun(105, [uploadedPrBundle(9)], { pullRequests: [9] })],
  });
  assert.notEqual(runTestSiteWorkflow(staleClosedAssociation, { lane: "pr9", testRun: 105 }).status, 0);
  assert.notEqual(runTestSiteWorkflow(staleClosedAssociation, { lane: "alpha", testRun: 105 }).status, 0);
});

test("test-site.yml: accepts open PR 7's own run 101 for pr7 and custom row slug lanes", () => {
  const state = reusedBranchState();
  for (const lane of ["pr7", "alpha"]) {
    const res = runTestSiteWorkflow(state, { lane, testRun: 101 });
    assert.equal(res.status, 0, `lane=${lane} failed: ${res.stderr}`);
    assert.equal(res.outputs.revision, SHA);
    assert.equal(res.outputs.artifact, uploadedPrBundle(7).name);
    assert.equal(res.downloaded.runId, 101);
    assert.equal(res.downloaded.artifact.originPr, 7);
  }
});

test("test-site.yml: rejects expired, ambiguous, mismatched, non-main-base, fork, failed, and unnumbered PR runs", () => {
  const expired = reusedBranchState({ pr7BundleExpired: true });
  assert.notEqual(runTestSiteWorkflow(expired, { lane: "pr7", testRun: 101 }).status, 0);

  const twoOpen = reusedBranchState({ extraPulls: { 8: pull(8, { labels: [], timeline: [] }) } });
  assert.notEqual(runTestSiteWorkflow(twoOpen, { lane: "pr7", testRun: 101 }).status, 0);

  const valid = reusedBranchState();
  assert.notEqual(runTestSiteWorkflow(valid, { lane: "pr8", testRun: 101 }).status, 0);
  assert.notEqual(runTestSiteWorkflow(valid, { lane: "bad-lane", testRun: 101 }).status, 0);

  const movedHead = reusedBranchState({ pr7: { headSha: OTHER_SHA } });
  assert.notEqual(runTestSiteWorkflow(movedHead, { lane: "pr7", testRun: 101 }).status, 0);

  const nonMainBase = reusedBranchState({ pr7: { baseRef: "release" } });
  assert.notEqual(runTestSiteWorkflow(nonMainBase, { lane: "pr7", testRun: 101 }).status, 0);

  const badRuns = reusedBranchState({
    extraRuns: [
      prRun(201, [uploadedPrBundle(7)], { headRepo: "fork/riaklo", pullRequests: [7] }),
      prRun(202, [uploadedPrBundle(7)], { path: ".github/workflows/other.yml" }),
      prRun(203, [uploadedPrBundle(7)], { conclusion: "failure" }),
      prRun(204, [{ name: "web-test-site", originPr: 7, expired: false }]),
    ],
  });
  for (const runId of [201, 202, 203, 204]) {
    assert.notEqual(runTestSiteWorkflow(badRuns, { lane: "pr7", testRun: runId }).status, 0, `run ${runId} must fail`);
  }
});

test("test-site.yml: accepts exact main push runs on non-PR lanes and rejects invalid push lanes or SHAs", () => {
  const state = {
    pulls: {},
    runs: [
      prRun(301, [uploadedMainBundle()], { event: "push", headBranch: "main", headSha: MAIN_SHA }),
      prRun(302, [uploadedMainBundle()], { event: "push", headBranch: "other", headSha: MAIN_SHA }),
      prRun(303, [uploadedMainBundle({ expired: true })], { event: "push", headBranch: "main", headSha: MAIN_SHA }),
    ],
  };

  const ok = runTestSiteWorkflow(state, { lane: "smoke", testRun: 301, githubSha: MAIN_SHA });
  assert.equal(ok.status, 0, ok.stderr);
  assert.equal(ok.outputs.revision, MAIN_SHA);
  assert.equal(ok.outputs.artifact, "web-worker");
  assert.equal(ok.downloaded.artifact.name, "web-worker");

  assert.notEqual(runTestSiteWorkflow(state, { lane: "pr7", testRun: 301, githubSha: MAIN_SHA }).status, 0);
  assert.notEqual(runTestSiteWorkflow(state, { lane: "smoke", testRun: 301, githubSha: OTHER_SHA }).status, 0);
  assert.notEqual(runTestSiteWorkflow(state, { lane: "smoke", testRun: 302, githubSha: MAIN_SHA }).status, 0);
  assert.notEqual(runTestSiteWorkflow(state, { lane: "smoke", testRun: 303, githubSha: MAIN_SHA }).status, 0);
  assert.equal(runTestSiteWorkflow(state, { lane: "smoke", testRun: 301, githubRef: "refs/heads/feature" }).jobIfPassed, false);
});
