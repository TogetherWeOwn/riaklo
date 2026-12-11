const assert = require("node:assert/strict");
const test = require("node:test");
const { decide } = require("./ci-changes.cjs");

const every = { typecheck: true, build: true, test: true };
const none = { typecheck: false, build: false, test: false };

for (const [label, files, full] of [
  ["a path no rule lists", ["newdir/x.rs"], false],
  ["an unlisted path beside a docs change", ["docs/a.md", "tools/run.sh"], false],
  ["a failed diff", null, false],
  ["a push to main", ["docs/a.md"], true],
]) {
  test(`${label} runs every gate`, () => {
    assert.deepEqual(decide(files, full).outputs, every);
  });
}

test("a pull request that only touches docs runs no gate", () => {
  assert.deepEqual(decide(["docs/a.md", "README.md", "LICENSE"], false).outputs, none);
});
