const { appendFileSync, existsSync, readFileSync } = require("node:fs");

const ANCHOR = "282e0a621925426acc1ec62d807445accb8e5e5c";
const CONTEXT = "release / production";
// https://developers.cloudflare.com/workers/configuration/versions-and-deployments/rollbacks/
const ROLLBACK_LIMIT = 100;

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
        ...fields(s.description),
        ...Object.fromEntries(link.searchParams),
      };
    });
  const dbs = databases(entries.slice(lastSuccess + 1));
  const db = dbs[0] ?? "new";
  // For each success, the databases recorded by the entries since the success before it, retries included.
  const releases = [];
  // What each success says it left, as its link gives it: a name and a value for each version and the database.
  const completed = [];
  let since = 0;
  let newest = [];
  entries.forEach((s, i) => {
    if (s.state !== "success") return;
    releases.push(databases(entries.slice(since, i)));
    const link = URL.canParse(s.target_url) ? new URL(s.target_url) : null;
    completed.push({
      run: link?.pathname.split("/").pop() ?? "unknown",
      left: [...(link?.searchParams ?? [])].filter(([name]) => name !== "back"),
    });
    newest = entries.slice(since, i + 1);
    since = i + 1;
  });
  const open = pending.length ? { ...pending[0], db, dbs } : null;
  if (open) newest = entries.slice(since);
  return {
    released: lastSuccess >= 0,
    releases,
    // No rollback reaches versions older than these, and the summary has to fit in one environment variable.
    completed: completed.slice(-ROLLBACK_LIMIT),
    open,
    // The records of the release that is open or, with none open, closed last.
    records: newest.map(before),
  };
}

// What one record says ran before its release. An attempt records the web and API versions it found. A resume finds
// what a failed attempt left, so every record also names the last completed release, by the web version it left.
const before = (s) => {
  const { web, api } = s.state === "pending" ? fields(s.description) : {};
  const back = URL.canParse(s.target_url) ? new URL(s.target_url).searchParams.get("back") : null;
  return { web, api, back: back ?? undefined };
};

const databases = (entries) => [
  ...new Set(entries.filter((s) => s.state === "pending").map((s) => fields(s.description).db)),
].filter((id) => id && id !== "new");

const fields = (description) => Object.fromEntries(description.split(" ").map((pair) => pair.split("=")));

async function journalOnMain({ github, context }) {
  const { data: main } = await github.rest.git.getRef({ ...context.repo, ref: "heads/main" });
  if (main.object.sha !== context.sha) {
    throw new Error(`main has moved to ${main.object.sha}. Only the current main may be released.`);
  }
  const statuses = await github.paginate(github.rest.repos.listCommitStatusesForRef, {
    ...context.repo,
    ref: ANCHOR,
    per_page: 100,
  });
  // The newest entry's ID also changes when a release opens and closes between two reads.
  const ids = statuses.filter((s) => s.context.startsWith(CONTEXT)).map((s) => s.id);
  return { journal: JSON.stringify(summarize(statuses)), latest: String(Math.max(0, ...ids)) };
}

async function read(kit) {
  const { journal, latest } = await journalOnMain(kit);
  kit.core.exportVariable("RELEASE_JOURNAL", journal);
  kit.core.exportVariable("RELEASE_JOURNAL_LATEST", latest);
}

// The job summary only points at the log and holds no result, so a cut or failed write leaves none there. The
// verdict is printed only after that write succeeds.
const SUMMARY_NOTE = 'This inspection\'s verdict is the last log line of its step "Recheck main and the release journal, ' +
  'then report". Only a run whose every step ended without an error has one.';

// The inspection's last step. Its verdict was formed from the journal read before the provider reads, so it is
// reported only when main and the journal still match that read.
async function recheck(kit) {
  const verdict = runnerFile("inspection-verdict");
  if (!process.env.RELEASE_JOURNAL || !process.env.RELEASE_JOURNAL_LATEST || !existsSync(verdict)) {
    throw new Error("The inspection has no verdict to confirm. Nothing is reported.");
  }
  const { journal, latest } = await journalOnMain(kit);
  if (journal !== process.env.RELEASE_JOURNAL || latest !== process.env.RELEASE_JOURNAL_LATEST) {
    throw new Error("The release journal changed during the inspection, so its reads may mix two states. " +
      `First read ${process.env.RELEASE_JOURNAL} (newest ${process.env.RELEASE_JOURNAL_LATEST}), now ${journal} ` +
      `(newest ${latest}). Inspect again once no release runs.`);
  }
  if (!process.env.GITHUB_STEP_SUMMARY) throw new Error("The job summary is unavailable, so nothing is reported.");
  appendFileSync(process.env.GITHUB_STEP_SUMMARY, `${SUMMARY_NOTE}\n`);
  console.log(readFileSync(verdict, "utf8").trim());
}

async function record({ github, context }, state, description, details) {
  const run = `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`;
  await github.rest.repos.createCommitStatus({
    ...context.repo,
    sha: ANCHOR,
    // GitHub keeps at most 1,000 statuses per commit and context.
    context: `${CONTEXT} ${new Date().toISOString().slice(0, 7)}`,
    state,
    description,
    // A status description holds at most 140 characters, so the hostnames and the versions left ride in the link.
    target_url: `${run}?${new URLSearchParams(details)}`,
  });
}

const runnerFile = (name) => `${process.env.RUNNER_TEMP}/${name}`;
const plan = () => JSON.parse(readFileSync(runnerFile("release-plan.json"), "utf8"));

async function open(kit) {
  const { journal, hosts, back } = plan();
  await record(kit, "pending", journal, { ...hosts, ...back });
}

async function remember(kit) {
  if (!existsSync(runnerFile("release-database"))) return;
  const id = readFileSync(runnerFile("release-database"), "utf8").trim();
  const { journal, hosts, back } = plan();
  await record(kit, "pending", journal.replace("db=new", `db=${id}`), { ...hosts, ...back });
}

// The publish step writes release-verified.json only after its last read showed its own uploads serving together.
// Without that file nothing is closed.
async function close(kit) {
  const left = JSON.parse(readFileSync(runnerFile("release-verified.json"), "utf8"));
  await record(kit, "success", `released ${kit.context.sha}`, { ...left, ...plan().back });
}

module.exports = { ANCHOR, CONTEXT, close, open, read, recheck, remember, summarize };
