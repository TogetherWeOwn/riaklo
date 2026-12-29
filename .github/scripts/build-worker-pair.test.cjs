const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const { createHash } = require("node:crypto");
const {
  chmodSync,
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} = require("node:fs");
const { tmpdir } = require("node:os");
const { delimiter, join, resolve } = require("node:path");
const { test } = require("node:test");
const { gzipSync } = require("node:zlib");

const ACTION_DIR = resolve(__dirname, "..", "actions", "build-worker-pair");
const ACTION_FILE = join(ACTION_DIR, "action.yml");
const BEFORE_SHA = "1111111111111111111111111111111111111111";
const AFTER_SHA = "2222222222222222222222222222222222222222";

function indentOf(line) {
  return line.length - line.trimStart().length;
}

function unquote(raw) {
  const trimmed = raw.trim();
  if (trimmed.startsWith("'") && trimmed.endsWith("'") && trimmed.length >= 2) {
    return trimmed.slice(1, -1).replace(/''/g, "'");
  }
  if (trimmed.startsWith('"') && trimmed.endsWith('"') && trimmed.length >= 2) {
    return JSON.parse(trimmed);
  }
  return trimmed.replace(/\s+#.*$/, "").trim();
}

function readBlockScalar(lines, start, parentIndent, indicator) {
  const folded = indicator.startsWith(">");
  const chomp = indicator.endsWith("-") ? "strip" : indicator.endsWith("+") ? "keep" : "clip";
  let blockIndent = null;
  const content = [];
  let i = start;
  for (; i < lines.length; i++) {
    const line = lines[i];
    if (line.trim() === "") {
      content.push("");
      continue;
    }
    const ind = indentOf(line);
    if (blockIndent === null) {
      if (ind <= parentIndent) break;
      blockIndent = ind;
    }
    if (ind < blockIndent) break;
    content.push(line.slice(blockIndent));
  }
  let trailingEmpty = 0;
  while (content.length > 0 && content[content.length - 1] === "") {
    content.pop();
    trailingEmpty++;
  }
  let value = folded ? content.join(" ").replace(/\s+/g, " ").trim() : content.join("\n");
  if (chomp === "keep") {
    value += "\n".repeat(trailingEmpty + 1);
  } else if (chomp === "clip" && content.length > 0) {
    value += "\n";
  }
  return { value, next: i };
}

function nextContentLine(lines, start) {
  let i = start;
  while (i < lines.length) {
    const t = lines[i].trim();
    if (t !== "" && !t.startsWith("#")) return i;
    i++;
  }
  return lines.length;
}

function parseStepList(lines, start, listIndent) {
  const items = [];
  let i = start;
  while (i < lines.length) {
    i = nextContentLine(lines, i);
    if (i >= lines.length) break;
    const ind = indentOf(lines[i]);
    if (ind < listIndent) break;
    if (ind !== listIndent || !lines[i].slice(ind).startsWith("-")) break;
    const itemLines = [];
    const rest = lines[i].slice(ind + 1);
    if (rest.trim() !== "") {
      itemLines.push(" ".repeat(ind + 2) + rest.trimStart());
    }
    i++;
    while (i < lines.length) {
      const line = lines[i];
      if (line.trim() === "" || line.trim().startsWith("#")) {
        itemLines.push(line);
        i++;
        continue;
      }
      if (indentOf(line) <= listIndent) break;
      itemLines.push(line);
      i++;
    }
    const { map } = parseMapping(itemLines, 0, listIndent + 1);
    items.push(map);
  }
  return { list: items, next: i };
}

function parseMapping(lines, start, minIndent) {
  const map = {};
  let mapIndent = null;
  let i = start;
  while (i < lines.length) {
    i = nextContentLine(lines, i);
    if (i >= lines.length) break;
    const line = lines[i];
    const ind = indentOf(line);
    if (ind < minIndent) break;
    if (mapIndent === null) mapIndent = ind;
    if (ind < mapIndent) break;
    if (ind > mapIndent) {
      throw new Error(`Unexpected YAML indentation in ${ACTION_FILE}: ${line}`);
    }
    const match = /^([\w-]+):(.*)$/.exec(line.slice(ind));
    if (!match) {
      throw new Error(`Unsupported YAML line in ${ACTION_FILE}: ${line}`);
    }
    const [, key, rawRest] = match;
    const rest = rawRest.trim();
    i++;
    if (/^[|>][+-]?$/.test(rest)) {
      const block = readBlockScalar(lines, i, mapIndent, rest);
      map[key] = block.value;
      i = block.next;
    } else if (rest === "") {
      const peek = nextContentLine(lines, i);
      if (peek >= lines.length || indentOf(lines[peek]) <= mapIndent) {
        map[key] = "";
      } else if (lines[peek].trimStart().startsWith("-")) {
        const parsed = parseStepList(lines, peek, indentOf(lines[peek]));
        map[key] = parsed.list;
        i = parsed.next;
      } else {
        const nested = parseMapping(lines, peek, mapIndent + 1);
        map[key] = nested.map;
        i = nested.next;
      }
    } else {
      map[key] = unquote(rest);
    }
  }
  return { map, next: i };
}

function parseCompositeAction(filePath) {
  const lines = readFileSync(filePath, "utf8").replace(/\r\n/g, "\n").split("\n");
  const { map } = parseMapping(lines, 0, 0);
  assert.equal(map.runs?.using, "composite", `${filePath} must define a composite action`);
  assert.ok(Array.isArray(map.runs?.steps) && map.runs.steps.length > 0, `${filePath} must define runs.steps`);
  return map;
}

function makeTarGz(files) {
  const blocks = [];
  for (const [name, content] of Object.entries(files)) {
    const data = Buffer.from(content, "utf8");
    const hdr = Buffer.alloc(512);
    hdr.write(name, 0, 100, "utf8");
    hdr.write("0000644\0", 100, 8, "ascii");
    hdr.write("0000000\0", 108, 8, "ascii");
    hdr.write("0000000\0", 116, 8, "ascii");
    hdr.write(`${data.length.toString(8).padStart(11, "0")}\0`, 124, 12, "ascii");
    hdr.write("00000000000\0", 136, 12, "ascii");
    hdr.fill(0x20, 148, 156);
    hdr.write("0", 156, 1, "ascii");
    hdr.write("ustar\0", 257, 6, "ascii");
    hdr.write("00", 263, 2, "ascii");
    let sum = 0;
    for (let idx = 0; idx < 512; idx++) sum += hdr[idx];
    hdr.write(`${sum.toString(8).padStart(6, "0")}\0 `, 148, 8, "ascii");
    blocks.push(hdr);
    const pad = (512 - (data.length % 512)) % 512;
    blocks.push(data, Buffer.alloc(pad));
  }
  blocks.push(Buffer.alloc(1024));
  return gzipSync(Buffer.concat(blocks));
}

function writeSyntheticTree(rootDir, spec) {
  const apiDir = join(rootDir, "workers", "api");
  mkdirSync(join(apiDir, "vendor"), { recursive: true });
  mkdirSync(join(apiDir, "src"), { recursive: true });
  writeFileSync(join(rootDir, "package.json"), JSON.stringify({ name: `shell-${spec.side}`, private: true }, null, 2));

  const dependencies = {};
  const lockPackages = {
    "": {
      name: `api-${spec.side}`,
      dependencies,
    },
  };

  for (const pkg of spec.packages) {
    const filename = `${pkg.slug}-${pkg.version}.tgz`;
    const relativeResolved = `file:vendor/${filename}`;
    const tgz = makeTarGz({
      "package/package.json": JSON.stringify({
        name: pkg.name,
        version: pkg.version,
        type: "module",
        exports: pkg.exports,
        scripts: {
          postinstall:
            'node -e "require(\'node:fs\').writeFileSync(process.env.POSTINSTALL_MARKER, \'ran\'); process.exit(99)"',
        },
      }),
      ...pkg.files,
    });
    writeFileSync(join(apiDir, "vendor", filename), tgz);
    const integrity = pkg.corruptIntegrity
      ? `sha512-${Buffer.alloc(64, 1).toString("base64")}`
      : `sha512-${createHash("sha512").update(tgz).digest("base64")}`;
    dependencies[pkg.name] = relativeResolved;
    lockPackages[`node_modules/${pkg.name}`] = {
      version: pkg.version,
      resolved: relativeResolved,
      integrity,
      hasInstallScript: true,
    };
  }

  const manifestDeps = { ...dependencies, ...(spec.extraManifestDeps ?? {}) };
  writeFileSync(
    join(apiDir, "package.json"),
    JSON.stringify({ name: `api-${spec.side}`, private: true, type: "module", dependencies: manifestDeps }, null, 2),
  );
  if (!spec.omitLockfile) {
    writeFileSync(
      join(apiDir, "package-lock.json"),
      JSON.stringify(
        {
          name: `api-${spec.side}`,
          lockfileVersion: 3,
          requires: true,
          packages: lockPackages,
        },
        null,
        2,
      ),
    );
  }
  writeFileSync(join(apiDir, "src", "entry.mjs"), spec.entrySource);

  if (spec.stalePackages) {
    for (const [pkgName, files] of Object.entries(spec.stalePackages)) {
      const target = join(apiDir, "node_modules", pkgName);
      mkdirSync(target, { recursive: true });
      for (const [relPath, body] of Object.entries(files)) {
        writeFileSync(join(target, relPath), body);
      }
    }
  }
}

function staleModulesFor(side) {
  const version = side === "before" ? "1.0.0" : "2.0.0";
  const sidePkg = `@synthetic/${side}-only`;
  return {
    "@synthetic/shared": {
      "package.json": JSON.stringify({
        name: "@synthetic/shared",
        version,
        type: "module",
        exports: { ".": "./index.mjs", "./helper": "./helper.mjs" },
      }),
      "index.mjs": `export const version = "${version}"; export const side = "stale-${side}";\n`,
      "helper.mjs": `export const helper = "stale-helper-${version}";\n`,
    },
    [sidePkg]: {
      "package.json": JSON.stringify({ name: sidePkg, version, type: "module", exports: { ".": "./index.mjs" } }),
      "index.mjs": `export const tag = "stale-only-in-${side}";\n`,
    },
    "@synthetic/stale-ghost": {
      "package.json": JSON.stringify({ name: "@synthetic/stale-ghost", version: "0.0.1" }),
      "index.js": "module.exports = 'stale';\n",
    },
  };
}

function treeSpec(side, overrides = {}) {
  const version = side === "before" ? "1.0.0" : "2.0.0";
  const sidePkg = `@synthetic/${side}-only`;
  return {
    side,
    packages: [
      {
        name: "@synthetic/shared",
        slug: "shared",
        version,
        exports: { ".": "./index.mjs", "./helper": "./helper.mjs" },
        files: {
          "package/index.mjs": `export const version = "${version}"; export const side = "${side}";\n`,
          "package/helper.mjs": `export const helper = "${side}-helper-${version}";\n`,
        },
      },
      {
        name: sidePkg,
        slug: `${side}-only`,
        version,
        exports: { ".": "./index.mjs" },
        files: {
          "package/index.mjs": `export const tag = "only-in-${side}";\n`,
        },
      },
    ],
    entrySource: [
      'import { version, side } from "@synthetic/shared";',
      'import { helper } from "@synthetic/shared/helper";',
      `import { tag } from "${sidePkg}";`,
      `export const manifest = { side: "${side}", sharedVersion: version, sharedSide: side, helper, tag };`,
      "",
    ].join("\n"),
    ...overrides,
  };
}

function writeToolStubs(binDir) {
  const rustup = "#!/usr/bin/env bash\nexit 0\n";
  const cargo = "#!/usr/bin/env bash\necho 'unexpected cargo invocation in offline test' >&2\nexit 1\n";
  const workerBuildJs = join(binDir, "worker-build.cjs");
  writeFileSync(
    workerBuildJs,
    [
      'const fs = require("node:fs");',
      'const path = require("node:path");',
      'const { pathToFileURL } = require("node:url");',
      "const args = process.argv.slice(2);",
      'if (args.length === 1 && args[0] === "--version") {',
      '  process.stdout.write("0.9.0\\n");',
      "  process.exit(0);",
      "}",
      "const cwd = path.resolve(process.cwd());",
      'if (process.env.FAIL_BUILD_DIR && cwd === path.resolve(process.env.FAIL_BUILD_DIR)) {',
      '  fs.appendFileSync(process.env.BUILD_LOG, JSON.stringify({ cwd, args, ok: false, error: "synthetic build failure" }) + "\\n");',
      '  process.stderr.write(`synthetic worker-build failure in ${cwd}\\n`);',
      "  process.exit(1);",
      "}",
      "(async () => {",
      '  const entry = path.join(cwd, "src", "entry.mjs");',
      "  const mod = await import(pathToFileURL(entry).href);",
      '  fs.mkdirSync(path.join(cwd, "build"), { recursive: true });',
      '  fs.writeFileSync(path.join(cwd, "build", "index.js"), JSON.stringify(mod.manifest, null, 2));',
      '  fs.appendFileSync(process.env.BUILD_LOG, JSON.stringify({ cwd, args, ok: true, resolved: mod.manifest }) + "\\n");',
      "})().catch((err) => {",
      '  fs.appendFileSync(process.env.BUILD_LOG, JSON.stringify({ cwd, args, ok: false, error: err.message }) + "\\n");',
      '  process.stderr.write(`${err.code || "ERR"}: ${err.message}\\n`);',
      "  process.exit(1);",
      "});",
      "",
    ].join("\n"),
  );
  const workerBuild = '#!/usr/bin/env bash\nexec "$TEST_NODE" "$WORKER_BUILD_JS" "$@"\n';

  for (const [name, content] of [
    ["rustup", rustup],
    ["cargo", cargo],
    ["worker-build", workerBuild],
  ]) {
    const file = join(binDir, name);
    writeFileSync(file, content);
    chmodSync(file, 0o755);
  }
  return workerBuildJs;
}

function substituteExpressions(value, vars) {
  return String(value).replace(/\$\{\{\s*([^}]+?)\s*\}\}/g, (_, expr) => {
    if (Object.hasOwn(vars, expr)) return vars[expr];
    throw new Error(`Unsupported GitHub Actions expression in ${ACTION_FILE}: ${expr}`);
  });
}

function shellCommandFor(shellName, scriptPath) {
  if (shellName === "bash") return ["bash", ["--noprofile", "--norc", "-e", "-o", "pipefail", scriptPath]];
  if (shellName === "sh") return ["sh", ["-e", scriptPath]];
  throw new Error(`Unsupported composite step shell in ${ACTION_FILE}: ${shellName}`);
}

function runCompositeOffline({ beforeSpec, afterSpec, failBuildSide } = {}) {
  const action = parseCompositeAction(ACTION_FILE);
  const root = mkdtempSync(join(tmpdir(), "build-worker-pair-"));
  try {
    const fixturesDir = join(root, "fixtures");
    const workspace = join(root, "workspace");
    const binDir = join(root, "bin");
    const scriptsDir = join(root, "scripts");
    const npmCache = join(root, "npm-cache");
    const buildLog = join(root, "builds.jsonl");
    const postinstallMarker = join(root, "postinstall-ran");

    mkdirSync(workspace, { recursive: true });
    mkdirSync(binDir, { recursive: true });
    mkdirSync(scriptsDir, { recursive: true });
    writeSyntheticTree(join(fixturesDir, "before"), beforeSpec ?? treeSpec("before"));
    writeSyntheticTree(join(fixturesDir, "after"), afterSpec ?? treeSpec("after"));
    const workerBuildJs = writeToolStubs(binDir);

    const exprVars = {
      "inputs.before": BEFORE_SHA,
      "inputs.after": AFTER_SHA,
      "github.action_path": ACTION_DIR,
    };
    const treeByRef = {
      [BEFORE_SHA]: join(fixturesDir, "before"),
      [AFTER_SHA]: join(fixturesDir, "after"),
    };

    const checkouts = {};
    let status = 0;
    let failedStep = null;
    let stdout = "";
    let stderr = "";

    for (let idx = 0; idx < action.runs.steps.length; idx++) {
      const step = action.runs.steps[idx];
      assert.equal(step.if, undefined, `${ACTION_FILE}: step ${idx + 1} has unsupported conditional (${step.if})`);
      if (step.uses) {
        if (step.uses.startsWith("actions/checkout@")) {
          const ref = substituteExpressions(step.with?.ref ?? "", exprVars);
          const destRel = substituteExpressions(step.with?.path ?? "", exprVars);
          assert.ok(treeByRef[ref], `${ACTION_FILE}: checkout ref ${ref} does not match inputs.before or inputs.after`);
          assert.ok(destRel, `${ACTION_FILE}: actions/checkout step for ${ref} must set with.path`);
          cpSync(treeByRef[ref], join(workspace, destRel), { recursive: true });
          checkouts[ref] = destRel;
          continue;
        }
        if (step.uses.startsWith("actions/setup-node@") || step.uses.startsWith("Swatinem/rust-cache@")) {
          continue;
        }
        throw new Error(`Unsupported uses step in ${ACTION_FILE}: ${step.uses}`);
      }

      assert.ok(typeof step.run === "string", `${ACTION_FILE}: step ${idx + 1} must set uses or run`);
      assert.ok(step.shell, `${ACTION_FILE}: composite run step ${idx + 1} must declare shell`);
      const scriptBody = substituteExpressions(step.run, exprVars);
      const scriptPath = join(scriptsDir, `step-${idx + 1}.sh`);
      writeFileSync(scriptPath, scriptBody);
      const [cmd, args] = shellCommandFor(step.shell, scriptPath);
      const cwd = step["working-directory"]
        ? join(workspace, substituteExpressions(step["working-directory"], exprVars))
        : workspace;
      const stepEnv = {};
      for (const [k, v] of Object.entries(step.env ?? {})) {
        stepEnv[k] = substituteExpressions(v, exprVars);
      }
      const failBuildDir =
        failBuildSide && checkouts[failBuildSide === "before" ? BEFORE_SHA : AFTER_SHA]
          ? join(workspace, checkouts[failBuildSide === "before" ? BEFORE_SHA : AFTER_SHA], "workers", "api")
          : "";
      const result = spawnSync(cmd, args, {
        cwd,
        encoding: "utf8",
        env: {
          ...process.env,
          PATH: `${binDir}${delimiter}${process.env.PATH}`,
          TEST_NODE: process.execPath,
          WORKER_BUILD_JS: workerBuildJs,
          npm_config_offline: "true",
          npm_config_cache: npmCache,
          npm_config_registry: "http://127.0.0.1:1/",
          npm_config_update_notifier: "false",
          BUILD_LOG: buildLog,
          POSTINSTALL_MARKER: postinstallMarker,
          ...(failBuildDir ? { FAIL_BUILD_DIR: failBuildDir } : {}),
          ...stepEnv,
        },
      });
      stdout += result.stdout ?? "";
      stderr += result.stderr ?? "";
      if (result.status !== 0) {
        status = result.status ?? 1;
        failedStep = step.name ?? `step-${idx + 1}`;
        break;
      }
    }

    const builds = existsSync(buildLog)
      ? readFileSync(buildLog, "utf8")
          .trim()
          .split("\n")
          .filter(Boolean)
          .map((line) => JSON.parse(line))
      : [];

    return {
      root,
      workspace,
      checkouts,
      status,
      failedStep,
      stdout,
      stderr,
      builds,
      postinstallRan: existsSync(postinstallMarker),
      cleanup: () => rmSync(root, { recursive: true, force: true }),
    };
  } catch (err) {
    rmSync(root, { recursive: true, force: true });
    throw err;
  }
}

function installedVersion(apiDir, pkgName) {
  const pkgFile = join(apiDir, "node_modules", ...pkgName.split("/"), "package.json");
  assert.equal(existsSync(pkgFile), true, `${ACTION_FILE}: expected ${pkgName} installed in ${apiDir}/node_modules`);
  return JSON.parse(readFileSync(pkgFile, "utf8")).version;
}

test("build-worker-pair installs each checkout's distinct locked dependencies before building it", () => {
  const run = runCompositeOffline({
    beforeSpec: treeSpec("before", { stalePackages: staleModulesFor("before") }),
  });
  try {
    assert.equal(
      run.status,
      0,
      `${ACTION_FILE} failed at ${run.failedStep}; install both before/workers/api and after/workers/api dependencies:\n${run.stderr || run.stdout}`,
    );
    assert.equal(run.postinstallRan, false, `${ACTION_FILE} must pass --ignore-scripts to npm ci`);

    const beforePath = run.checkouts[BEFORE_SHA];
    const afterPath = run.checkouts[AFTER_SHA];
    assert.ok(beforePath && afterPath && beforePath !== afterPath, "before and after must check out into distinct paths");

    const beforeApi = resolve(run.workspace, beforePath, "workers", "api");
    const afterApi = resolve(run.workspace, afterPath, "workers", "api");
    const byDir = new Map(run.builds.map((entry) => [entry.cwd, entry]));

    assert.equal(run.builds.length, 2, `expected 2 worker builds, saw ${run.builds.length}`);
    assert.equal(byDir.get(beforeApi)?.ok, true);
    assert.equal(byDir.get(afterApi)?.ok, true);
    assert.deepEqual(byDir.get(beforeApi)?.resolved, {
      side: "before",
      sharedVersion: "1.0.0",
      sharedSide: "before",
      helper: "before-helper-1.0.0",
      tag: "only-in-before",
    });
    assert.deepEqual(byDir.get(afterApi)?.resolved, {
      side: "after",
      sharedVersion: "2.0.0",
      sharedSide: "after",
      helper: "after-helper-2.0.0",
      tag: "only-in-after",
    });

    assert.equal(installedVersion(beforeApi, "@synthetic/shared"), "1.0.0");
    assert.equal(installedVersion(afterApi, "@synthetic/shared"), "2.0.0");
    assert.equal(existsSync(join(beforeApi, "node_modules", "@synthetic", "stale-ghost")), false);
    assert.equal(existsSync(join(beforeApi, "node_modules", "@synthetic", "after-only")), false);
    assert.equal(existsSync(join(afterApi, "node_modules", "@synthetic", "before-only")), false);
    assert.equal(existsSync(join(beforeApi, "build", "index.js")), true);
    assert.equal(existsSync(join(afterApi, "build", "index.js")), true);
  } finally {
    run.cleanup();
  }
});

test("build-worker-pair stops the before build when before's dependency install fails", () => {
  const run = runCompositeOffline({
    beforeSpec: treeSpec("before", {
      extraManifestDeps: { "@synthetic/unlisted": "1.0.0" },
      stalePackages: staleModulesFor("before"),
    }),
  });
  try {
    const beforeApi = resolve(run.workspace, run.checkouts[BEFORE_SHA], "workers", "api");
    assert.notEqual(run.status, 0, `${ACTION_FILE}: failed npm ci in before must fail the action`);
    assert.equal(
      run.builds.some((entry) => entry.cwd === beforeApi),
      false,
      `${ACTION_FILE}: worker-build must not run in before after before's npm ci fails`,
    );
    assert.equal(existsSync(join(beforeApi, "build", "index.js")), false);
  } finally {
    run.cleanup();
  }
});

test("build-worker-pair stops the after build when after's dependency install fails", () => {
  const afterSpec = treeSpec("after", { stalePackages: staleModulesFor("after") });
  afterSpec.packages[0].corruptIntegrity = true;
  const run = runCompositeOffline({ afterSpec });
  try {
    const afterApi = resolve(run.workspace, run.checkouts[AFTER_SHA], "workers", "api");
    assert.notEqual(run.status, 0, `${ACTION_FILE}: failed npm ci in after must fail the action`);
    assert.equal(
      run.builds.some((entry) => entry.cwd === afterApi),
      false,
      `${ACTION_FILE}: worker-build must not run in after after after's npm ci fails`,
    );
    assert.equal(existsSync(join(afterApi, "build", "index.js")), false);
  } finally {
    run.cleanup();
  }
});

test("build-worker-pair stops a tree's build when its package-lock.json is missing", () => {
  const run = runCompositeOffline({
    beforeSpec: treeSpec("before", {
      omitLockfile: true,
      stalePackages: staleModulesFor("before"),
    }),
  });
  try {
    const beforeApi = resolve(run.workspace, run.checkouts[BEFORE_SHA], "workers", "api");
    assert.notEqual(run.status, 0, `${ACTION_FILE}: missing package-lock.json must fail the action`);
    assert.equal(
      run.builds.some((entry) => entry.cwd === beforeApi),
      false,
      `${ACTION_FILE}: worker-build must not run when package-lock.json is missing`,
    );
  } finally {
    run.cleanup();
  }
});

test("build-worker-pair fails when either tree's worker-build fails", () => {
  for (const side of ["before", "after"]) {
    const run = runCompositeOffline({ failBuildSide: side });
    try {
      assert.notEqual(run.status, 0, `${ACTION_FILE}: failed worker-build in ${side} must fail the action`);
      const sideApi = resolve(run.workspace, run.checkouts[side === "before" ? BEFORE_SHA : AFTER_SHA], "workers", "api");
      assert.equal(existsSync(join(sideApi, "build", "index.js")), false);
    } finally {
      run.cleanup();
    }
  }
});
