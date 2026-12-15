// The production release journal: commit statuses on the repository's first commit, which every
// later commit reaches. A release adds "pending" before its first write and "success" once both
// hostnames are verified. The oldest pending entry since the last success still describes
// production from before anything unfinished touched it, however many retries follow. A database
// that release created is added to the journal, so every retry is held to the same one.
// The hostnames go in the run link's query, because a description holds only 140 characters.
// GitHub keeps 1,000 statuses per commit and context, so each month gets its own context.
const { existsSync, readFileSync } = require("node:fs");

const ANCHOR = "282e0a621925426acc1ec62d807445accb8e5e5c";
const CONTEXT = "release / production";

function summarize(statuses) {
  const entries = statuses.filter((s) => s.context.startsWith(CONTEXT)).sort((a, b) => a.id - b.id);
  const lastSuccess = entries.map((s) => s.state).lastIndexOf("success");
  const pending = entries
    .slice(lastSuccess + 1)
    .filter((s) => s.state === "pending")
    .map((s) => {
      const link = new URL(s.target_url);
      return {
        run: link.pathname.split("/").pop(),
        at: s.created_at,
        ...Object.fromEntries(s.description.split(" ").map((pair) => pair.split("="))),
        ...Object.fromEntries(link.searchParams),
      };
    });
  const db = pending.map((entry) => entry.db).find((id) => id !== "new") ?? "new";
  return { released: lastSuccess >= 0, open: pending.length ? { ...pending[0], db } : null };
}

async function read({ github, context, core }) {
  const { data: main } = await github.rest.git.getRef({ ...context.repo, ref: "heads/main" });
  if (main.object.sha !== context.sha) {
    throw new Error(`main has moved to ${main.object.sha}. Only the current main may be released.`);
  }
  const statuses = await github.paginate(github.rest.repos.listCommitStatusesForRef, {
    ...context.repo,
    ref: ANCHOR,
    per_page: 100,
  });
  core.exportVariable("RELEASE_JOURNAL", JSON.stringify(summarize(statuses)));
}

async function record({ github, context }, state, description, hosts) {
  const run = `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`;
  await github.rest.repos.createCommitStatus({
    ...context.repo,
    sha: ANCHOR,
    context: `${CONTEXT} ${new Date().toISOString().slice(0, 7)}`,
    state,
    description,
    target_url: hosts ? `${run}?${new URLSearchParams(hosts)}` : run,
  });
}

const runnerFile = (name) => `${process.env.RUNNER_TEMP}/${name}`;
const plan = () => JSON.parse(readFileSync(runnerFile("release-plan.json"), "utf8"));

async function open(kit) {
  const { journal, hosts } = plan();
  await record(kit, "pending", journal, hosts);
}

async function remember(kit) {
  if (!existsSync(runnerFile("release-database"))) return;
  const id = readFileSync(runnerFile("release-database"), "utf8").trim();
  const { journal, hosts } = plan();
  await record(kit, "pending", journal.replace("db=new", `db=${id}`), hosts);
}

async function close(kit) {
  await record(kit, "success", `released ${kit.context.sha}`);
}

module.exports = { ANCHOR, CONTEXT, close, open, read, remember, summarize };
