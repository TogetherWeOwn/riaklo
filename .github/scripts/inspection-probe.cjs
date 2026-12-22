// Proof only, removed again before review. Runs one pass of the inspection, prints what GitHub answered to each of its
// requests, and fails unless this pass itself was given real runs and jobs that name what it asked for.
const { writeFileSync } = require("node:fs");
const journal = require("./release-journal.cjs");

const RUNS = /\/actions\/workflows\/deploy-production\.yml\/runs(\?|$)/;
const JOBS = /\/actions\/runs\/(\d+)\/attempts\/(\d+)\/jobs(\?|$)/;
const ofRun = ({ id, run_attempt, path, url, previous_attempt_url, head_branch, event, status, conclusion }) =>
  ({ id, run_attempt, path, url, previous_attempt_url, head_branch, event, status, conclusion });
const ofJob = ({ id, run_id, run_attempt, run_url, name, status, conclusion, steps }) =>
  ({ id, run_id, run_attempt, run_url, name, status, conclusion, steps: steps?.map((s) => `${s.name}: ${s.conclusion}`) });

module.exports = async ({ github, context, core }, pass) => {
  const answers = [];
  let asker = "the pass";
  const print = (kind, value) => console.log(`PROBE ${pass} ${kind} ${JSON.stringify(value)}`);
  github.hook.wrap("request", async (request, options) => {
    const { method, url } = github.request.endpoint(options);
    const [, run, attempt] = url.match(JOBS) ?? [];
    const asked = { asker, method, url, run: Number(run), attempt: Number(attempt) };
    const keep = (status, headers = {}, more) => {
      answers.push({ ...asked, status, ...more });
      print("answer", { ...answers.at(-1), date: headers.date, request: headers["x-github-request-id"],
        needs: headers["x-accepted-github-permissions"], limit: headers["x-ratelimit-limit"] });
    };
    try {
      const response = await request(options);
      const { workflow_runs, jobs, total_count } = response.data;
      keep(response.status, response.headers, { total_count, runs: workflow_runs?.map(ofRun), jobs: jobs?.map(ofJob) });
      return response;
    } catch (error) {
      keep(error.status ?? 0, error.response?.headers, { message: error.message });
      throw error;
    }
  });

  // The pass accepts only the commit that main has now, so this branch cannot stand in for main unless it says so here.
  asker = "the probe";
  const { data: main } = await github.rest.git.getRef({ ...context.repo, ref: "heads/main" });
  asker = "the pass";
  const onMain = Object.create(context, { sha: { value: main.object.sha } });
  if (pass === "recheck") {
    writeFileSync(`${process.env.RUNNER_TEMP}/inspection-verdict`,
      "PROBE ONLY. No provider was read, so this is no verdict. Run no rollback. Consumer ready: no.\n");
  }
  await journal[pass]({ github, context: onMain, core: { ...core, exportVariable: (name, value) => {
    print(name, value);
    core.exportVariable(name, value);
  } } });

  const own = (url) => answers.filter((a) => a.asker === "the pass" && url.test(a.url));
  const must = (fact, holds) => {
    print(holds ? "PASS" : "FAIL", fact);
    if (!holds) core.setFailed(`${pass}: not shown that ${fact}`);
  };
  const runs = own(RUNS).flatMap((a) => a.runs ?? []);
  const lists = own(JOBS);
  // The pass stops at the first attempt that settles its answer. Every other attempt is asked for with the same client.
  asker = "the probe";
  for (const run of runs) {
    for (let attempt = run.run_attempt; attempt > 0; attempt -= 1) {
      if (lists.some((a) => a.run === run.id && a.attempt === attempt)) continue;
      await github.paginate(github.rest.actions.listJobsForWorkflowRunAttempt,
        { ...context.repo, run_id: run.id, attempt_number: attempt, per_page: 100 }).catch(() => {});
    }
  }
  const all = answers.filter((a) => JOBS.test(a.url));
  const names = (a) => a.jobs?.length > 0 && a.jobs.length === a.total_count && a.jobs.every((job) => Number.isInteger(job.id) &&
    job.run_id === a.run && job.run_attempt === a.attempt && job.run_url.endsWith(`/actions/runs/${a.run}`));
  must("every request was a GET and was answered with 200", answers.every((a) => a.method === "GET" && a.status === 200));
  must("the pass itself listed real deployment runs, all of them", own(RUNS).length > 0 && runs.length > 0 && own(RUNS).every((a) => a.total_count === runs.length));
  must("each run names this workflow, itself and its newest attempt", runs.length > 0 && runs.every((run) => Number.isInteger(run.id) &&
    run.path === ".github/workflows/deploy-production.yml" && run.url.endsWith(`/actions/runs/${run.id}`) && run.run_attempt > 0 &&
    run.previous_attempt_url === (run.run_attempt > 1 ? `${run.url}/attempts/${run.run_attempt - 1}` : null)));
  must("the pass itself listed the jobs of an attempt, and each names that run and attempt", lists.length > 0 && lists.every(names));
  must("so do the jobs of every attempt of every run", runs.length > 0 && runs.every((run) => Array.from({ length: run.run_attempt }, (_, n) => n + 1)
    .every((n) => all.some((a) => a.run === run.id && a.attempt === n && names(a)))));
};
