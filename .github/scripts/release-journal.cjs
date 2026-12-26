const { appendFileSync, existsSync, readFileSync } = require("node:fs");

const ANCHOR = "282e0a621925426acc1ec62d807445accb8e5e5c";
const CONTEXT = "release / production";
// https://developers.cloudflare.com/workers/configuration/versions-and-deployments/rollbacks/
const ROLLBACK_LIMIT = 100;
const WORKFLOW = "deploy-production.yml";
// The step of that workflow that migrates the database and uploads both Workers, and the one that needs it to succeed.
const PUBLISH_STEP = "Publish the release";
const CLOSE_STEP = "Close the release and publish the deploy commit status";

const entriesOf = (statuses) =>
  statuses.filter((s) => s.context.startsWith(CONTEXT)).sort((a, b) => a.id - b.id);

function summarize(statuses) {
  const entries = entriesOf(statuses);
  const lastSuccess = entries.map((s) => s.state).lastIndexOf("success");
  const pending = entries.slice(lastSuccess + 1).filter((s) => s.state === "pending");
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
    const { run, attempt, recorded } = origin(s);
    completed.push({ run, attempt, left: recorded });
    newest = entries.slice(since, i + 1);
    since = i + 1;
  });
  const open = pending.length ? { ...opening(pending[0]), at: pending[0].created_at, db, dbs } : null;
  if (open) newest = entries.slice(since);
  return {
    released: lastSuccess >= 0,
    releases,
    // No rollback reaches versions older than these, and the summary has to fit in one environment variable.
    completed: completed.slice(-ROLLBACK_LIMIT),
    open,
    // Each attempt at the release that is open or, with none open, closed last, and the versions it found.
    attempts: newest.filter((s) => s.state === "pending").map(opening).map(({ web, api }) => ({ web, api })),
  };
}

// What a status's link gives: the run and the attempt that wrote the status, and what they recorded in it.
const origin = (s) => {
  const link = URL.canParse(s.target_url) ? new URL(s.target_url) : null;
  const [, run = "unknown", attempt = "unknown"] =
    link?.pathname.match(/\/runs\/([^/]+)(?:\/attempts\/([^/]+))?$/) ?? [];
  return { run, attempt, recorded: [...(link?.searchParams ?? [])] };
};

const opening = (s) => {
  const { run, recorded } = origin(s);
  return { run, ...fields(s.description), ...Object.fromEntries(recorded) };
};

const databases = (entries) => [
  ...new Set(entries.filter((s) => s.state === "pending").map((s) => fields(s.description).db)),
].filter((id) => id && id !== "new");

const fields = (description) => Object.fromEntries(description.split(" ").map((pair) => pair.split("=")));

const named = ({ run, attempt }) => `run ${run} attempt ${attempt}`;

const time = (text) => {
  const at = Date.parse(text);
  if (Number.isNaN(at)) throw new Error("a run without a readable time");
  return at;
};

// Whether GitHub's row of a run names a run of this workflow and its newest attempt, and whether a job names the run and the
// attempt that were asked for. GitHub's schema lets a path end in "@" and a branch.
const namesItsRun = ({ id, run_attempt, path, url, previous_attempt_url }) =>
  Number.isInteger(id) && Number.isInteger(run_attempt) && run_attempt > 0 &&
  String(path).split("@")[0] === `.github/workflows/${WORKFLOW}` && String(url).endsWith(`/actions/runs/${id}`) &&
  previous_attempt_url === (run_attempt > 1 ? `${url}/attempts/${run_attempt - 1}` : null);
const namesItsAttempt = (job, run, attempt) =>
  Number.isInteger(job.id) && job.run_id === run.id && job.run_url === run.url && job.run_attempt === attempt;

// What GitHub Actions proves about one attempt, or null. Its state is "published" once it began publishing, with when that
// began and when its job ended, "skipped" if its job stopped before that, or "unstarted" if no runner took its job. A job
// that ran can lack its steps or its runner in GitHub's answer, so a field that is missing, or that contradicts another,
// proves nothing.
function published(run, attempt, jobs) {
  const newest = attempt === run.run_attempt;
  if (!jobs.length) return newest && run.conclusion === "startup_failure" ? { state: "unstarted" } : null;
  const [job] = jobs;
  if (jobs.length > 1 || job.status !== "completed" || (newest && job.conclusion !== run.conclusion)) return null;
  const steps = job.steps ?? [];
  const publish = steps.findIndex((step) => step.name === PUBLISH_STEP);
  if (publish < 0) {
    // GitHub gives a job that no runner took the time of its creation as its start. Every other job starts later.
    const unstarted = ["cancelled", "skipped"].includes(job.conclusion) && job.steps && !steps.length &&
      !job.runner_id && !job.runner_name && job.created_at && job.started_at === job.created_at;
    return unstarted ? { state: "unstarted" } : null;
  }
  const { conclusion, started_at } = steps[publish];
  const ended = time(job.completed_at);
  if (!conclusion || steps.filter((step) => step.name === PUBLISH_STEP).length > 1) return null;
  if (conclusion !== "skipped") {
    const at = time(started_at);
    return at <= ended ? { state: "published", at, ended } : null;
  }
  // GitHub skips that step only once the job is cancelled or a step before it failed, and then the closing step too.
  const cause = job.conclusion === "cancelled" || (job.conclusion === "failure" &&
    steps.slice(0, publish).some((step) => ["failure", "cancelled"].includes(step.conclusion)));
  const closed = steps.some((step) => step.name === CLOSE_STEP && step.conclusion !== "skipped");
  return cause && !closed ? { state: "skipped" } : null;
}

// The attempt that began publishing last, as { run, attempt }, or { unproven } with the reason. A rerun keeps its run's
// ID, commit and place in GitHub's list, so only both numbers name an attempt and only the time of its publish step
// orders it. The journal can lack that attempt, which can have migrated the database, so its entries have to name it.
async function latestPublish({ github, context }, statuses) {
  const all = async (method, params) => {
    let total;
    const rows = await github.paginate(method, { ...context.repo, per_page: 100, ...params }, ({ data }) => {
      total = data.total_count;
      return data;
    });
    if (rows.length !== total) throw new Error(`it listed ${rows.length} of ${total} rows`);
    return rows;
  };
  const runs = await all(github.rest.actions.listWorkflowRuns, { workflow_id: WORKFLOW });
  // The outcome in a record of another run or attempt proves nothing about the one asked for, so identities come first.
  const strange = runs.find((run, at) => !namesItsRun(run) || runs.findIndex(({ id }) => id === run.id) < at);
  if (strange) throw new Error(`its record of run ${strange.id} does not name one run and attempt of ${WORKFLOW}`);
  const jobIds = new Set();
  const running = runs.find((run) => run.status !== "completed");
  if (running) {
    const attempt = named({ run: running.id, attempt: running.run_attempt });
    return { unproven: `${attempt} of \`Deploy production\` has not ended. Inspect again once it has` };
  }
  const unsettled = (one) => ({
    unproven: `GitHub Actions does not show whether ${named(one)} was the last to begin "${PUBLISH_STEP}"`,
  });
  // A run is read only if it was updated after the last known publish began, so its own times have to agree on that.
  const odd = runs.find(({ created_at, run_started_at, updated_at }) =>
    time(created_at) > time(run_started_at) || time(run_started_at) > time(updated_at));
  if (odd) return unsettled({ run: odd.id, attempt: odd.run_attempt });
  const found = [];
  const skipped = new Set();
  for (const run of runs.sort((a, b) => time(b.updated_at) - time(a.updated_at))) {
    if (found.some((other) => other.at > time(run.updated_at))) break;
    let nextBegan = Infinity;
    for (let attempt = run.run_attempt; attempt > 0; attempt -= 1) {
      const one = { run: String(run.id), attempt: String(attempt) };
      const jobs = await all(github.rest.actions.listJobsForWorkflowRunAttempt, {
        run_id: run.id,
        attempt_number: attempt,
      });
      for (const job of jobs) {
        if (!namesItsAttempt(job, run, attempt) || jobIds.has(job.id)) {
          throw new Error(`its job for ${named(one)} does not name that run and attempt, or is listed twice`);
        }
        jobIds.add(job.id);
      }
      const outcome = published(run, attempt, jobs);
      // No job is older than its run, and the attempts of a run follow each other. So a job that ended before this attempt
      // began or after the next one did is not this attempt's. GitHub gives the start of the newest attempt only.
      const began = time(attempt === run.run_attempt ? run.run_started_at : run.created_at);
      const isOutside = ({ created_at, completed_at }) => time(created_at) < time(run.created_at) ||
        time(completed_at) < began || time(completed_at) > nextBegan;
      if (!outcome || jobs.some(isOutside)) return unsettled(one);
      if (outcome.state === "skipped") skipped.add(named(one));
      if (outcome.state === "published") {
        found.push({ ...one, ...outcome });
        break; // Earlier attempts of a run ended before this one started.
      }
      nextBegan = Math.min(time(run.run_started_at), ...jobs.map((job) => time(job.created_at)));
    }
  }
  const [latest, ...others] = found.sort((a, b) => b.at - a.at);
  if (!latest) return { unproven: `GitHub Actions shows no attempt that began "${PUBLISH_STEP}"` };
  // The workflow runs one job at a time, so every other attempt ended before the last one began.
  if (others.some((other) => other.ended >= latest.at)) return unsettled(latest);
  // The close of the last completed release and every entry since.
  const entries = entriesOf(statuses);
  const known = entries.slice(Math.max(entries.findLastIndex((s) => s.state === "success"), 0)).map(origin).map(named);
  const at = known.lastIndexOf(named(latest));
  if (at < 0) {
    return {
      unproven: `${named(latest)} was the last to begin "${PUBLISH_STEP}", and the newest journal entries do not name ` +
        "that run and attempt, so it can have changed the database unrecorded",
    };
  }
  const later = known.slice(at + 1).find((name) => !skipped.has(name));
  if (later) {
    return {
      unproven: `the journal lists ${later} after ${named(latest)}, and GitHub Actions does not show that it never ` +
        `began "${PUBLISH_STEP}"`,
    };
  }
  return { run: latest.run, attempt: latest.attempt };
}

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
  // Only an inspection uses this, so a release goes on without it.
  const publish = await latestPublish({ github, context }, statuses).catch((error) => ({
    unproven: `GitHub Actions could not be read (${error.message}). Inspect again`,
  }));
  return { journal: JSON.stringify({ ...summarize(statuses), publish }), latest: String(Math.max(0, ...ids)) };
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
    throw new Error("The release journal changed during the inspection, or `Deploy production` runs did, so its reads " +
      "may mix two states. " +
      `First read ${process.env.RELEASE_JOURNAL} (newest ${process.env.RELEASE_JOURNAL_LATEST}), now ${journal} ` +
      `(newest ${latest}). Inspect again once no release runs.`);
  }
  if (!process.env.GITHUB_STEP_SUMMARY) throw new Error("The job summary is unavailable, so nothing is reported.");
  appendFileSync(process.env.GITHUB_STEP_SUMMARY, `${SUMMARY_NOTE}\n`);
  console.log(readFileSync(verdict, "utf8").trim());
}

async function record({ github, context }, state, description, details) {
  const run = `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`;
  const attempt = `${run}/attempts/${process.env.GITHUB_RUN_ATTEMPT}`;
  await github.rest.repos.createCommitStatus({
    ...context.repo,
    sha: ANCHOR,
    // GitHub keeps at most 1,000 statuses per commit and context.
    context: `${CONTEXT} ${new Date().toISOString().slice(0, 7)}`,
    state,
    description,
    // A status description holds at most 140 characters, so the hostnames and the versions left ride in the link.
    target_url: `${attempt}?${new URLSearchParams(details)}`,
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

// The publish step writes release-verified.json only after its last read showed its own uploads serving together.
// Without that file nothing is closed.
async function close(kit) {
  const left = JSON.parse(readFileSync(runnerFile("release-verified.json"), "utf8"));
  await record(kit, "success", `released ${kit.context.sha}`, left);
}

module.exports = { ANCHOR, CONTEXT, close, open, read, recheck, remember, summarize };
