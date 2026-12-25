const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const { readdirSync, readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");

const stripComments = (text) => text.replace(/^\s*#.*\r?\n/gm, "");
const stripInlineComment = (line) => line.replace(/[ \t]*#.*$/, "");
const read = (dir, files) =>
  files.map((file) => ({
    file,
    text: stripComments(readFileSync(join(__dirname, "..", dir, file), "utf8")),
  }));
const list = (dir) => readdirSync(join(__dirname, "..", dir));
const workflows = read("workflows", list("workflows").filter((f) => /\.ya?ml$/.test(f)));
const actions = read("actions", list("actions").map((name) => join(name, "action.yml")));

function jobs(text) {
  const afterJobs = text.split(/^jobs:[ \t]*(?:#.*)?\r?\n/m)[1] ?? "";
  const body = afterJobs.split(/^(?=[^\s#])/m)[0];
  const found = {};
  for (const block of body.split(/^(?=  [\w-]+:[ \t]*(?:#.*)?\r?\n)/m)) {
    const name = /^  ([\w-]+):[ \t]*(?:#.*)?\r?\n/.exec(block)?.[1];
    if (name) found[name] = block;
  }
  return found;
}

const header = (block) => block.split(/^ {4}steps:[ \t]*(?:#.*)?\r?\n/m)[0];
const steps = (block) => (block.split(/^ {4}steps:[ \t]*(?:#.*)?\r?\n/m)[1] ?? "").split(/^ {6}- /m).slice(1);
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

function parseNeeds(jobBlock) {
  const lines = header(jobBlock).split(/\r?\n/);
  const start = lines.findIndex((line) => /^ {4}needs:(?:$|[ \t#])/.test(line));
  if (start === -1) return [];
  const first = stripInlineComment(lines[start].replace(/^ {4}needs:/, "")).trim();
  if (first && !first.startsWith("[")) return [first.replace(/^['"]|['"]$/g, "")].filter(Boolean);
  const collected = first ? [first] : [];
  let inFlow = first.startsWith("[") && !first.includes("]");
  if (!first || inFlow) {
    for (let i = start + 1; i < lines.length; i++) {
      const raw = lines[i];
      if (/^\s*(?:#.*)?$/.test(raw)) continue;
      const clean = stripInlineComment(raw).trim();
      if (inFlow || (!collected.length && clean.startsWith("["))) {
        collected.push(clean);
        if (clean.includes("]")) break;
        inFlow = true;
        continue;
      }
      if (/^ {4}[^\s-]/.test(raw) || /^ {0,3}\S/.test(raw)) break;
      collected.push(clean);
    }
  }
  const text = collected.join(" ").trim();
  if (!text) return [];
  if (text.startsWith("[")) {
    const end = text.indexOf("]");
    const inner = end === -1 ? text.slice(1) : text.slice(1, end);
    return inner.split(",").map((item) => item.trim().replace(/^['"]|['"]$/g, "")).filter(Boolean);
  }
  if (collected.some((line) => line.startsWith("-"))) {
    return collected
      .filter((line) => line.startsWith("-"))
      .map((line) => line.slice(1).trim().replace(/^['"]|['"]$/g, ""))
      .filter(Boolean);
  }
  return [text.replace(/^['"]|['"]$/g, "")].filter(Boolean);
}

function parseOutputs(jobBlock) {
  if (!jobBlock) return [];
  const lines = header(jobBlock).split(/\r?\n/);
  const start = lines.findIndex((line) => /^ {4}outputs:[ \t]*(?:#.*)?$/.test(line));
  if (start === -1) return [];
  const keys = [];
  for (let i = start + 1; i < lines.length; i++) {
    const line = lines[i];
    if (/^\s*(?:#.*)?$/.test(line)) continue;
    if (/^ {0,4}\S/.test(line)) break;
    const match = /^ {6}([\w-]+):/.exec(line);
    if (match) keys.push(match[1]);
  }
  return keys;
}

const jobGates = (block) => [
  ...new Set([...condition(header(block), 4).matchAll(/needs\.changes\.outputs\.([\w-]+)/g)].map((m) => m[1])),
];

function extractNeedsEnvVar(normalizedStep) {
  const envBlock = /^ {8}env:[ \t]*(?:#.*)?\r?\n((?:(?: {10}.*|[ \t]*)\r?\n?)*)/m.exec(normalizedStep)?.[1] ?? "";
  return /^ {10}([A-Za-z_]\w*):[ \t]*['"]?\$\{\{\s*toJSON\(needs\)\s*\}\}['"]?[ \t]*(?:#.*)?$/m.exec(envBlock)?.[1] ?? null;
}

function extractStepRun(normalizedStep) {
  const lines = normalizedStep.split(/\r?\n/);
  const idx = lines.findIndex((line) => /^ {8}run:[ \t]*/.test(line));
  if (idx === -1) return null;
  const rest = lines[idx].replace(/^ {8}run:[ \t]*/, "");
  if (!/^\|[+-]?(?:[ \t]*#.*)?$/.test(rest)) return rest.trim();
  const body = [];
  let indent = null;
  for (let i = idx + 1; i < lines.length; i++) {
    const line = lines[i];
    if (/^[ \t]*$/.test(line)) {
      body.push("");
      continue;
    }
    const spaces = /^ */.exec(line)[0].length;
    if (indent === null) {
      if (spaces <= 8) break;
      indent = spaces;
    }
    if (spaces < indent) break;
    body.push(line.slice(indent));
  }
  return body.join("\n").trimEnd();
}

function runCheckGateSteps(gateSteps, results) {
  let last = { status: 0, stdout: "", stderr: "" };
  for (const { envVar, script } of gateSteps) {
    last = spawnSync("bash", ["-eo", "pipefail", "-c", script], {
      env: { PATH: process.env.PATH, [envVar]: JSON.stringify(results) },
      encoding: "utf8",
    });
    assert.equal(last.error, undefined, `failed to run Check gate step: ${last.error?.message}`);
    assert.equal(last.signal, null, `Check gate step terminated by signal ${last.signal}`);
    if (last.status !== 0) return last;
  }
  return last;
}

function findCheckGate(rawText) {
  const allJobs = jobs(stripComments(rawText));
  const checkEntries = Object.entries(allJobs).filter(([, block]) =>
    /^ {4}name:[ \t]*['"]?Check['"]?[ \t]*(?:#.*)?$/m.test(header(block)),
  );
  assert.equal(
    checkEntries.length,
    1,
    checkEntries.length === 0
      ? 'ci.yml must define a job with "name: Check". Branch protection requires Check by name.'
      : `ci.yml must define only one job with "name: Check", found ${checkEntries.map(([id]) => id).join(", ")}.`,
  );
  const [checkId, checkBlock] = checkEntries[0];
  const others = Object.fromEntries(Object.entries(allJobs).filter(([id]) => id !== checkId));
  const needs = parseNeeds(checkBlock);
  const gateSteps = steps(checkBlock)
    .map((raw) => {
      const step = " ".repeat(8) + raw;
      return { step, envVar: extractNeedsEnvVar(step), script: extractStepRun(step) };
    })
    .filter(({ envVar }) => envVar !== null);
  return { allJobs, checkId, checkBlock, others, needs, gateSteps };
}

function assertCiCheckGate(rawText) {
  const { allJobs, checkId, checkBlock, others, needs, gateSteps } = findCheckGate(rawText);

  const checkIf = condition(header(checkBlock), 4).replace(/[ \t]*#.*$/gm, "").trim();
  assert.match(
    checkIf,
    /^(?:\$\{\{\s*)?always\(\)(?:\s*\}\})?$/,
    `${checkId} in ci.yml must use "if: \${{ always() }}". A skipped Check reports success to branch protection when a prerequisite fails or is cancelled.`,
  );

  const missing = Object.keys(others).filter((name) => !needs.includes(name));
  assert.deepEqual(
    missing,
    [],
    `Add ${missing.join(", ")} to ${checkId}.needs in ci.yml. Branch protection requires only Check, so a job outside needs can fail and the pull request still merges.`,
  );

  const unknown = needs.filter((name) => !Object.hasOwn(others, name));
  assert.deepEqual(unknown, [], `Remove unknown job ${unknown.join(", ")} from ${checkId}.needs in ci.yml.`);

  for (const [name, block] of Object.entries(allJobs)) {
    assert.doesNotMatch(
      header(block),
      /^ {4}continue-on-error:[ \t]*(?!false(?:[ \t#]|$))\S/m,
      `Remove continue-on-error from ${name} in ci.yml. GitHub reports a failed continue-on-error job as success to Check.`,
    );
  }

  assert.ok(
    gateSteps.length > 0,
    `${checkId} in ci.yml must pass \${{ toJSON(needs) }} to its gate step so every needed job result is evaluated.`,
  );
  for (const { step, script } of gateSteps) {
    assert.ok(script, `${checkId} gate step in ci.yml must have a run script.`);
    assert.doesNotMatch(
      step,
      /^ {8}continue-on-error:[ \t]*(?!false(?:[ \t#]|$))\S/m,
      `Remove continue-on-error from the ${checkId} gate step in ci.yml.`,
    );
    const stepIf = condition(step, 8).replace(/[ \t]*#.*$/gm, "").trim();
    assert.match(
      stepIf,
      /^(?:|(?:\$\{\{\s*)?always\(\)(?:\s*\}\})?)$/,
      `Remove the conditional if from the ${checkId} gate step in ci.yml so it always runs.`,
    );
  }

  const otherNames = Object.keys(others);
  const changesOutputs = parseOutputs(others.changes);
  const gatesByJob = Object.fromEntries(otherNames.map((name) => [name, jobGates(others[name])]));
  const makeResults = (overrides = {}, gateValues = {}) => {
    const outputs =
      gateValues === null ? {} : Object.fromEntries(changesOutputs.map((key) => [key, gateValues[key] ?? "true"]));
    return Object.fromEntries(
      otherNames.map((name) => [
        name,
        name === "changes" ? { result: overrides[name] ?? "success", outputs } : { result: overrides[name] ?? "success" },
      ]),
    );
  };

  const scenarios = [["all prerequisites succeed", makeResults(), true]];
  for (const name of otherNames) {
    scenarios.push(
      [`${name} failed`, makeResults({ [name]: "failure" }), false],
      [`${name} cancelled`, makeResults({ [name]: "cancelled" }), false],
      [`${name} skipped while all gates are true`, makeResults({ [name]: "skipped" }), false],
    );
  }

  if (Object.hasOwn(others, "changes") && changesOutputs.length > 0) {
    const allFalse = Object.fromEntries(changesOutputs.map((key) => [key, "false"]));
    const gatedJobs = otherNames.filter((name) => gatesByJob[name].length > 0);
    const ungatedJobs = otherNames.filter((name) => gatesByJob[name].length === 0);
    const docsOnly = Object.fromEntries(gatedJobs.map((name) => [name, "skipped"]));

    scenarios.push(
      ["changes failed and gated jobs skipped with empty outputs", makeResults({ ...docsOnly, changes: "failure" }, null), false],
      ["all changes gates false and gated jobs skipped", makeResults(docsOnly, allFalse), true],
    );
    for (const name of ungatedJobs) {
      scenarios.push([
        `ungated job ${name} skipped even when all changes gates are false`,
        makeResults({ ...docsOnly, [name]: "skipped" }, allFalse),
        false,
      ]);
    }
    for (const name of gatedJobs) {
      for (const gate of gatesByJob[name]) {
        scenarios.push([
          `${name} skipped while its ${gate} gate is true`,
          makeResults({ ...docsOnly, [name]: "skipped" }, { ...allFalse, [gate]: "true" }),
          false,
        ]);
      }
    }
  }

  for (const [label, results, shouldPass] of scenarios) {
    const run = runCheckGateSteps(gateSteps, results);
    if (shouldPass) {
      assert.equal(run.status, 0, `${checkId} should pass when ${label}\n${run.stdout}${run.stderr}`);
    } else {
      assert.ok(
        run.status > 0 && run.status < 126,
        `${checkId} must fail (exit 1..125) when ${label}, got exit ${run.status}\n${run.stdout}${run.stderr}`,
      );
    }
  }
}

test("ci.yml: the required Check job gates every other job", () => {
  assertCiCheckGate(workflows.find((w) => w.file === "ci.yml").text);
});

const defaultCheckScript = `          echo "$RESULTS" | jq -r 'to_entries[] | "\\(.key): \\(.value.result)"'
          echo "$RESULTS" | jq -e '.changes.outputs as $gates
            | {build: ["build", "typecheck"]} as $renamed
            | all(to_entries[];
                .value.result == "success"
                or (.value.result == "skipped"
                  and (($renamed[.key] // [.key]) | all(.[]; $gates[.] == "false"))))' > /dev/null`;

function makeCiFixture({
  extraJobs = "",
  lintExtra = "",
  checkId = "check",
  checkName = "Check",
  checkIf = "${{ always() }}",
  checkNeeds = "    needs:\n      [\n        changes,\n        lint,\n        build,\n      ]",
  envVar = "RESULTS",
  envExpr = "${{ toJSON(needs) }}",
  stepExtra = "",
  script = defaultCheckScript,
} = {}) {
  return [
    "name: CI\non:\n  pull_request:\n  push:\n    branches:\n      - main\njobs:",
    "  changes:\n    name: Changes\n    runs-on: ubuntu-24.04\n    outputs:\n      typecheck: ${{ steps.detect.outputs.typecheck }}\n      build: ${{ steps.detect.outputs.build }}\n    steps:\n      - run: echo ok",
    extraJobs,
    `  lint:\n    name: Lint${lintExtra ? `\n${lintExtra}` : ""}\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo ok`,
    "  build:\n    name: Build\n    needs: changes\n    if: ${{ !cancelled() && (needs.changes.outputs.build != 'false' || needs.changes.outputs.typecheck != 'false') }}\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo ok",
    [
      `  ${checkId}:`,
      checkName ? `    name: ${checkName}` : "",
      checkIf ? `    if: ${checkIf}` : "",
      checkNeeds ?? "",
      "    runs-on: ubuntu-24.04",
      "    steps:",
      "      - name: Require every job to pass",
      stepExtra,
      `        env:\n          ${envVar}: ${envExpr}`,
      `        run: |\n${script}`,
    ]
      .filter(Boolean)
      .join("\n"),
  ]
    .filter(Boolean)
    .join("\n") + "\n";
}

test("ci.yml Check fixtures: c8e58f8 and 9cc22ec omissions pass Check unprotected and fail policy", () => {
  const replays = [
    [
      "c8e58f8 secrets job",
      "secrets",
      "  secrets:\n    name: Secret scan\n    if: github.event_name != 'workflow_dispatch'\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo scan",
    ],
    [
      "9cc22ec secret-scan job",
      "secret-scan",
      "  secret-scan:\n    name: Secret scan\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo scan",
    ],
  ];

  for (const [label, omittedJob, jobYaml] of replays) {
    const omittedFixture = makeCiFixture({ extraJobs: jobYaml });
    const { needs, gateSteps } = findCheckGate(omittedFixture);
    assert.ok(!needs.includes(omittedJob), `${label}: fixture must omit ${omittedJob}`);
    const omittedNeedsPayload = Object.fromEntries(
      needs.map((name) => [
        name,
        name === "changes" ? { result: "success", outputs: { typecheck: "true", build: "true" } } : { result: "success" },
      ]),
    );
    assert.equal(
      runCheckGateSteps(gateSteps, omittedNeedsPayload).status,
      0,
      `${label}: omitting ${omittedJob} lets Check pass even if ${omittedJob} failed`,
    );
    assert.throws(
      () => assertCiCheckGate(omittedFixture),
      new RegExp(`Add ${omittedJob} to check\\.needs`),
      `${label}: policy must reject omitted ${omittedJob}`,
    );

    const fixedFixture = makeCiFixture({
      extraJobs: jobYaml,
      checkNeeds: `    needs:\n      [\n        changes,\n        ${omittedJob},\n        lint,\n        build,\n      ]`,
    });
    assertCiCheckGate(fixedFixture);
  }
});

test("ci.yml Check fixtures: rejects broken gate rules, parser bypasses, and ignored prerequisite failures", () => {
  const secretScanJob = "  secret-scan:\n    name: Secret scan\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo scan";

  const rejected = [
    ["missing if: always()", makeCiFixture({ checkIf: null }), /always\(\)/],
    ["if: !cancelled() skips Check on cancellation", makeCiFixture({ checkIf: "${{ !cancelled() }}" }), /always\(\)/],
    ["renamed Check job name", makeCiFixture({ checkName: "CI Check" }), /name: Check/],
    ["c8e58f8-style ci-ok job without name: Check", makeCiFixture({ checkId: "ci-ok", checkName: "Rust checks" }), /name: Check/],
    ["empty same-line needs: []", makeCiFixture({ checkNeeds: "    needs: []" }), /Add changes, lint, build to check\.needs/],
    ["missing needs key", makeCiFixture({ checkNeeds: null }), /Add changes, lint, build to check\.needs/],
    ["unknown job in needs", makeCiFixture({ checkNeeds: "    needs: [changes, lint, build, ghost]" }), /Remove unknown job ghost/],
    [
      "inline comment in check.needs mentioning omitted job",
      makeCiFixture({
        extraJobs: secretScanJob,
        checkNeeds: "    needs:\n      [\n        changes,\n        lint,\n        build, # TODO: add secret-scan\n      ]",
      }),
      /Add secret-scan to check\.needs/,
    ],
    [
      "omitted job with trailing inline comment on job header",
      makeCiFixture({ extraJobs: secretScanJob.replace("  secret-scan:", "  secret-scan: # Boat parity") }),
      /Add secret-scan to check\.needs/,
    ],
    [
      "omitted job with trailing space on job header",
      makeCiFixture({ extraJobs: secretScanJob.replace("  secret-scan:", "  secret-scan: ") }),
      /Add secret-scan to check\.needs/,
    ],
    ["prerequisite job with continue-on-error: true", makeCiFixture({ lintExtra: "    continue-on-error: true" }), /continue-on-error/],
    ["Check gate step with continue-on-error: true", makeCiFixture({ stepExtra: "        continue-on-error: true" }), /continue-on-error/],
    ["Check gate step with conditional if", makeCiFixture({ stepExtra: "        if: success()" }), /conditional if/],
    ["Check gate step does not bind toJSON(needs)", makeCiFixture({ envExpr: "'{}'" }), /toJSON\(needs\)/],
    ["Check gate script always exits 0", makeCiFixture({ script: "          echo ok" }), /must fail.*failed/],
    [
      "c8e58f8-style gate script ignores a needed job",
      makeCiFixture({ script: defaultCheckScript.replace("all(to_entries[];", 'all(to_entries | map(select(.key != "lint"))[];') }),
      /must fail.*lint failed/,
    ],
    [
      "Check gate script allows any skipped job without checking changes gates",
      makeCiFixture({ script: defaultCheckScript.replace('and (($renamed[.key] // [.key]) | all(.[]; $gates[.] == "false"))', "") }),
      /must fail.*skipped/,
    ],
    [
      "Check gate script omits one of build's changes gates",
      makeCiFixture({ script: defaultCheckScript.replace('{build: ["build", "typecheck"]}', '{build: ["build"]}') }),
      /must fail.*build skipped while its typecheck gate is true/,
    ],
  ];

  for (const [label, fixture, pattern] of rejected) {
    assert.throws(() => assertCiCheckGate(fixture), pattern, label);
  }
});

test("ci.yml Check fixtures: accepts equivalent YAML layouts and internal renames", () => {
  const accepted = [
    ["4-space block sequence needs", makeCiFixture({ checkNeeds: "    needs:\n    - changes\n    - lint\n    - build" })],
    ["6-space block sequence needs", makeCiFixture({ checkNeeds: "    needs:\n      - changes\n      - lint\n      - build" })],
    ["same-line flow needs", makeCiFixture({ checkNeeds: "    needs: [changes, lint, build]" })],
    [
      "scalar needs in two-job workflow",
      `name: CI
on:
  pull_request:
jobs:
  lint:
    name: Lint
    runs-on: ubuntu-24.04
    steps:
      - run: echo ok
  check:
    name: Check
    if: always()
    needs: lint
    runs-on: ubuntu-24.04
    steps:
      - env:
          RESULTS: \${{ toJSON(needs) }}
        run: echo "$RESULTS" | jq -e 'all(to_entries[]; .value.result == "success")' > /dev/null
`,
    ],
    [
      "renamed job key, plain always(), and renamed env var",
      makeCiFixture({
        checkId: "ci-gate",
        checkIf: "always()",
        envVar: "NEEDS_JSON",
        script: defaultCheckScript.replaceAll("$RESULTS", "$NEEDS_JSON"),
      }),
    ],
  ];

  for (const [label, fixture] of accepted) {
    assert.doesNotThrow(() => assertCiCheckGate(fixture), label);
  }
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
