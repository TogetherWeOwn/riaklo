const TAG_PREFIX = "suite-core-";
const DEPLOY_STATUS = "deploy / production";
const MINIMUM_RELEASE_GAP_HOURS = 20;
const MINIMUM_RELEASE_GAP_MS = MINIMUM_RELEASE_GAP_HOURS * 60 * 60 * 1000;
const escapeRegExp = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const NIGHTLY_TAG = new RegExp(
  `^${escapeRegExp(TAG_PREFIX)}v(\\d+\\.\\d+\\.\\d+)-nightly\\.`,
);

function repositoryDefaultBranch(context) {
  const branch = context.payload.repository?.default_branch;
  if (!branch) {
    throw new Error("GitHub did not provide the repository default branch.");
  }
  return branch;
}

async function assertCommitOnDefaultBranch({ github, context, sha }) {
  const defaultBranch = repositoryDefaultBranch(context);
  const { data: comparison } = await github.rest.repos.compareCommitsWithBasehead({
    ...context.repo,
    basehead: `${sha}...${defaultBranch}`,
    per_page: 1,
  });
  if (comparison.status !== "ahead" && comparison.status !== "identical") {
    throw new Error(
      `Release commit ${sha} is not contained in ${defaultBranch} (${comparison.status}).`,
    );
  }
}

async function assertReleaseSource({ github, context, releaseChannel }) {
  if (releaseChannel === "preview") return;
  if (releaseChannel !== "stable" && releaseChannel !== "nightly") {
    throw new Error(`Unsupported release channel: ${releaseChannel}`);
  }

  const defaultBranch = repositoryDefaultBranch(context);
  if (context.eventName === "workflow_dispatch" && context.ref !== `refs/heads/${defaultBranch}`) {
    throw new Error(
      `${releaseChannel} releases must be dispatched from ${defaultBranch}; selected ${context.ref}. Use the preview channel for branch builds.`,
    );
  }

  await assertCommitOnDefaultBranch({ github, context, sha: context.sha });
}

async function isCommitLive({ github, context, sha }) {
  const { data } = await github.rest.repos.getCombinedStatusForRef({
    ...context.repo,
    ref: sha,
    per_page: 100,
  });
  return data.statuses.some((status) => status.context === DEPLOY_STATUS && status.state === "success");
}

async function assertCommitIsLive({ github, context, sha }) {
  if (!(await isCommitLive({ github, context, sha }))) {
    throw new Error(`Release commit ${sha} has no successful "${DEPLOY_STATUS}" status; it is not live.`);
  }
}

const isNightlyTag = (tag) => NIGHTLY_TAG.test(tag);

const RELEASES_QUERY = `
  query ($owner: String!, $repo: String!, $cursor: String) {
    repository(owner: $owner, name: $repo) {
      releases(first: 100, after: $cursor, orderBy: { field: CREATED_AT, direction: DESC }) {
        pageInfo { hasNextPage endCursor }
        nodes { tagName isDraft publishedAt }
      }
    }
  }
`;

// Returns the nightly with the newest publishedAt. Release order follows the
// tagged commit date, not publication, so every page is read unless `isSettled`
// says the newest nightly seen so far already decides the caller's answer.
async function findLatestNightly({ github, context, isSettled = () => false }) {
  let latest;
  let cursor = null;
  do {
    const { repository } = await github.graphql(RELEASES_QUERY, { ...context.repo, cursor });
    const { nodes, pageInfo } = repository.releases;
    for (const release of nodes) {
      if (release.isDraft || !release.publishedAt || !isNightlyTag(release.tagName)) continue;
      if (!latest || Date.parse(release.publishedAt) > Date.parse(latest.publishedAt)) {
        latest = release;
      }
    }
    if (latest && isSettled(latest)) return latest;
    cursor = pageInfo.hasNextPage ? pageInfo.endCursor : null;
  } while (cursor);
  return latest;
}

async function shouldReleaseNightly({ github, context, core, now = Date.now() }) {
  const isInGap = (release) => now - Date.parse(release.publishedAt) < MINIMUM_RELEASE_GAP_MS;
  const lastNightly = await findLatestNightly({ github, context, isSettled: isInGap });

  if (!lastNightly) {
    core.info("No published nightly found. Proceeding with release.");
    return true;
  }

  const tag = lastNightly.tagName;
  if (isInGap(lastNightly)) {
    core.info(`Nightly ${tag} was published less than ${MINIMUM_RELEASE_GAP_HOURS} hours ago. Skipping.`);
    return false;
  }

  const { data: comparison } = await github.rest.repos.compareCommitsWithBasehead({
    ...context.repo,
    basehead: `${tag}...${context.sha}`,
    per_page: 1,
  });
  if (comparison.status !== "ahead") {
    core.info(`Candidate commit is ${comparison.status} relative to ${tag}. Skipping.`);
    return false;
  }

  core.info(`New commits since ${tag}, and the ${MINIMUM_RELEASE_GAP_HOURS}-hour gap has passed.`);
  return true;
}

async function resolveLatestNightlyCommit({ github, context, core }) {
  const lastNightly = await findLatestNightly({ github, context });
  if (!lastNightly) {
    throw new Error("No published nightly found. Stable releases tag the latest nightly commit.");
  }

  const tag = lastNightly.tagName;
  const { data: commit } = await github.rest.repos.getCommit({ ...context.repo, ref: tag });
  const version = NIGHTLY_TAG.exec(tag)?.[1];
  if (!version) {
    throw new Error(`Cannot derive a stable version from nightly tag ${tag}.`);
  }

  core.info(`Latest nightly ${tag} shipped ${commit.sha} as a preview of ${version}.`);
  return { tag, sha: commit.sha, version };
}

async function resolveReleaseCommit({ github, context, core, dispatchChannel }) {
  const channel = dispatchChannel || "preview";
  const releaseChannel =
    context.eventName === "schedule" ? "nightly" : context.eventName === "workflow_dispatch" ? channel : "stable";

  await assertReleaseSource({ github, context, releaseChannel });

  if (context.eventName === "schedule") {
    const live = await isCommitLive({ github, context, sha: context.sha });
    core.setOutput("has_changes", live && (await shouldReleaseNightly({ github, context, core })));
    core.setOutput("ref", context.sha);
  } else if (context.eventName === "workflow_dispatch" && channel === "stable") {
    const { tag, sha, version } = await resolveLatestNightlyCommit({ github, context, core });
    await assertCommitOnDefaultBranch({ github, context, sha });
    core.notice(`Stable release tags ${sha}, the commit of ${tag}.`);
    core.setOutput("ref", sha);
    core.setOutput("nightly_version", version);
  } else {
    if (releaseChannel !== "preview") await assertCommitIsLive({ github, context, sha: context.sha });
    core.setOutput("ref", context.sha);
  }
}

module.exports = {
  DEPLOY_STATUS,
  MINIMUM_RELEASE_GAP_HOURS,
  TAG_PREFIX,
  assertCommitOnDefaultBranch,
  assertCommitIsLive,
  assertReleaseSource,
  isCommitLive,
  isNightlyTag,
  resolveReleaseCommit,
  shouldReleaseNightly,
  resolveLatestNightlyCommit,
};
