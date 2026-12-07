---
name: cipool-ops
description: Operate and troubleshoot the CIPool dashboard, callback redirects, controller HTTP API, or CLI. Use for GitHub App and billing onboarding, localhost or broken OAuth callbacks, worker checks and drain, repository or account settings, queue priority, routing previews, activity, health, recommendations, or dry-run acceptance on a running CIPool instance.
---

# Operate CIPool

Start with the target controller and the requested action. Read the target checkout's [AGENTS.md](../../AGENTS.md) and the operator's private handoff when available.

Before asking for access or repeating setup, inspect the live target read-only and reuse valid existing controller,
worker, cluster, SSH, GitHub, and registry configuration. Do not confuse unknown state with absent access. Ask only
for the narrowly missing permission, credential, identity proof, or owner decision, and name the check, exact scope,
resource, and purpose.

1. Confirm the controller's identity, mode, and access path before acting. A local dashboard can be backed by the deployed controller. Follow the handoff for the preview's write permissions and confirm the target with a safe status read.
2. For dashboard onboarding, callback redirects, worker and queue actions, and the GitHub App acceptance flow, read [Dashboard operations](references/dashboard.md). For a user's signed-in extension profile, also read [Playwright CLI attachment](../playwright-cli-attach/SKILL.md).
3. For endpoint checks, API operations, or CLI tasks, read [API and CLI operations](references/api-cli.md). Check fields and response handling against the running version's sources or docs when there is version drift.
4. Start onboarding and acceptance in dry run. Dry-run edits can still save local settings. Keep worker and repository admission explicit and pool only opted-in private repositories with trusted workflows. Live mode requires owner approval and a verified digest-pinned, non-root runner image that takes its JIT configuration on stdin. Use the authenticated dashboard or an authorized loopback connection.
5. Verify the resulting state after each change. Report the environment, what passed, and what remains. Distinguish simulated I/O, tests of the controller, and real-service evidence. Keep private worker, repo, account, and credential data out of Git and shared outputs.

Before any GitHub authorization, tell the human which person must act and point them to the dashboard's **View App permissions** or **View billing permission** disclosure. Confirm the exact permission names, access levels, purpose, repository/account/organization scope, and what that permission can change. App creation requests Metadata read, Actions read, Actions variables read/write, repository Administration read/write, and organization Administration read. Explain that organization Administration read is broader than billing, although CIPool calls only the billing endpoint. Personal billing Device Flow separately requests the GitHub user permission `Plan: read` and cannot change billing or plans. A fine-grained PAT for the approved hosted-workflow acceptance is separate from App permissions and should be restricted to that one repository with Metadata read (GitHub-required), Contents read/write, Actions read/write, and Workflows read/write. GitHub's REST API names file access `Contents`; do not substitute a separate Code permission unless GitHub confirms it maps to the Contents endpoint. Plan, Code quality, Pull requests, and Security events are unnecessary for writing and dispatching this workflow.

### Route jobs by contract, not by guesswork

- Never let an LLM or an ad-hoc heuristic choose where a CI job runs. Route by the workflow's explicit requirements
  and static GitHub labels: jobs that need a cluster runtime go to the Kubernetes lane.
- A Docker worker runs the runner in a container; it does not give the job a Docker daemon. The built-in executor
  exposes no Docker socket and starts no nested daemon, so keep jobs that use `services:`, `container:` or
  `docker build` hosted ([going live](../../docs/guides/going-live.md)). Route them to a lane only after verifying
  in-job daemon access on that lane; a static label alone does not provide it.
- A self-hosted scale-set job uses the scale-set name as its exact `runs-on` label. Do not assume it also advertises
  `self-hosted`, an OS, or an architecture label. Confirm live labels before requiring them.
- A single repository-wide runner variable works when every job has the same runtime needs. It cannot distinguish
  Docker jobs from non-Docker jobs in a mixed-capability workflow; give each job an explicit static `runs-on` contract.
- Verify the assigned runner name, head SHA, and final job conclusion in GitHub, and check the controller mode
  separately. A queued job says nothing about which backend will pick it up.
- Keep runner registration tokens and PATs per owner and per repository, stored in a secret manager. Do not print,
  export to workflow jobs, commit, or reuse token values; check only secret sync status and expiration metadata.
