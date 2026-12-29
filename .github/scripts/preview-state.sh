#!/usr/bin/env bash
# Decides whether a PR should have a preview, for preview.yml and preview-cleanup.yml.
# The `preview` label alone is no request: GitHub can refuse to remove it when the PR
# closes, and these workflows put it back (as github-actions) after a failed delete. So
# the PR must be open and labeled, and someone else must have added the label since the
# PR last closed or lost it. Call it inside the preview-<n> concurrency group.
# Prints {"head","gone","clear_label"}: `gone` when the site must go, and `clear_label`
# when an old label must go with it.
# Env: GH_TOKEN, GITHUB_REPOSITORY, PR_NUMBER.
set -euo pipefail

# shellcheck disable=SC2016 # GraphQL and jq variables, not shell ones.
gh api graphql -f owner="${GITHUB_REPOSITORY%/*}" -f name="${GITHUB_REPOSITORY#*/}" -F number="$PR_NUMBER" -f query='
  query ($owner: String!, $name: String!, $number: Int!) {
    repository(owner: $owner, name: $name) {
      pullRequest(number: $number) {
        state
        headRefOid
        labels(first: 100) { nodes { name } }
        timelineItems(last: 100, itemTypes: [LABELED_EVENT, UNLABELED_EVENT, CLOSED_EVENT]) {
          nodes {
            __typename
            ... on LabeledEvent { actor { login } label { name } }
            ... on UnlabeledEvent { label { name } }
          }
        }
      }
    }
  }' --jq '
  .data.repository.pullRequest
  | any(.labels.nodes[]; .name == "preview") as $labeled
  | (reduce .timelineItems.nodes[] as $event (false;
      if $event.__typename == "ClosedEvent" then false
      elif $event.label.name != "preview" then .
      elif $event.__typename == "UnlabeledEvent" then false
      else . or $event.actor.login != "github-actions" end)) as $requested
  | (.state != "OPEN" or ($labeled and $requested | not)) as $gone
  | {head: .headRefOid, gone: $gone, clear_label: ($gone and $labeled)}'
