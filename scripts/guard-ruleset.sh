#!/usr/bin/env bash
# Create or update the GitHub ruleset that makes the guard's checks binding on main (docs/guard.md):
# a pull request is required, the checks `data-shape` and `terms` (workflow `privacy`) must pass, and
# main cannot be force-pushed or deleted. Idempotent: an existing ruleset of the same name is updated.
#
#   scripts/guard-ruleset.sh [OWNER/REPO]        default: the repo `gh` sees here
#
# Needs `gh` logged in as a repo admin. CI's release still works: the `tag` job in ci.yml pushes tags,
# not commits to main, and this ruleset targets the branch main only (tags are a separate ruleset
# target). mcpjungle-watch.yml pushes its own branch and opens a pull request, which the rule allows.
# Nobody bypasses it, the owner included: set BYPASS_ADMINS=1 to let repository admins merge without
# the checks in an emergency (they still cannot force-push).
set -euo pipefail

repo=${1:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}
name="guard: main"
bypass='[]'
if [ "${BYPASS_ADMINS:-0}" = 1 ]; then
  bypass='[{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}]'   # 5 = admin
fi

body=$(cat <<JSON
{
  "name": "$name",
  "target": "branch",
  "enforcement": "active",
  "bypass_actors": $bypass,
  "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
  "rules": [
    {"type": "deletion"},
    {"type": "non_fast_forward"},
    {"type": "pull_request", "parameters": {
      "required_approving_review_count": 0, "dismiss_stale_reviews_on_push": false,
      "require_code_owner_review": false, "require_last_push_approval": false,
      "required_review_thread_resolution": false}},
    {"type": "required_status_checks", "parameters": {
      "strict_required_status_checks_policy": false,
      "required_status_checks": [
        {"context": "data-shape", "integration_id": 15368},
        {"context": "terms", "integration_id": 15368}]}}
  ]
}
JSON
)
# 15368 is the GitHub Actions app: only a check run from Actions satisfies the rule, not a status
# anyone with write access could post. The contexts are the job names in privacy.yml.

id=$(gh api "repos/$repo/rulesets" --paginate --jq ".[] | select(.name == \"$name\") | .id" | head -1)
if [ -n "$id" ]; then
  gh api -X PUT "repos/$repo/rulesets/$id" --input - <<<"$body" --jq '"updated ruleset \(.id): \(.name)"'
else
  gh api -X POST "repos/$repo/rulesets" --input - <<<"$body" --jq '"created ruleset \(.id): \(.name)"'
fi
