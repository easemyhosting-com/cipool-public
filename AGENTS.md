# CIPool contributor instructions

## Product and architecture

- CIPool is a standalone Python controller. It tracks GitHub Actions usage per account and routes opted-in private repositories between hosted GitHub Actions and a shared pool of ephemeral Docker runners.
- The controller owns one priority queue. Each worker's slots are shared across connected accounts and repositories. Worker class and resource headroom affect placement. GitHub assigns matching jobs to provisioned runners.
- The dashboard is the primary onboarding path ([docs/ONBOARDING.md](docs/ONBOARDING.md)). One shared GitHub App can be installed on multiple participating accounts. Each account installs it in the browser, chooses its repositories and authorizes billing separately. Workers can be registered over SSH or selected from peers visible to a connected Tailscale controller. Each worker gets a dedicated `cipool` login from the bootstrap script. Keep CLI workflows available.
- The controller can run as a host service, in Docker Compose with a Tailscale sidecar, or on Kubernetes. The current design, deployment shapes and trust boundaries are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md); the security analysis is in [docs/security/THREAT_MODEL.md](docs/security/THREAT_MODEL.md).
- The controller uses SQLite and runs as a single replica. Keep CIPool independently operable. FleetHub reporting is optional. Kubernetes ARC capacity is managed separately.

See [skills/](skills/) for the CIPool operations, project onboarding and Playwright browser attachment skills.

## Operational boundaries

- Start in dry run. Keep repository and worker admission explicit. Verify billing and repository access, host identity, SSH and Docker access, and drain behavior before enabling a live canary. Live mode requires owner approval and a verified, digest-pinned, non-root runner image that accepts its JIT payload through stdin.
- Pool only trusted workflows in opted-in private repositories. Preserve hosted fallback and drain behavior. Keep the dashboard bound to loopback and require authentication for remote access.
- Clearly distinguish simulated tests, checks run against the code, and behavior verified against real services.

## Privacy and Git checks

Keep PII, secrets, real account handles, deployment identifiers, inventory, and database contents out of repository files, filenames, commits, author and committer metadata, and PR text. Use synthetic examples and keep private denylist patterns outside Git. Enable the repository hooks in every checkout with `git config --local core.hooksPath .githooks`. Always run `pre-commit` and `commit-msg` before committing and `pre-push` before pushing. Fix findings before proceeding.

## Review, merge and release

- Before merging, run an independent review of the branch against `main` (Fluffle or CodeRabbit). Fix each valid finding and review again until no valid findings remain. Verify or refute unverified findings in the PR text. Merge only with green CI.
- Merge with rebase or fast-forward so commits keep the contributor identity they were made with. A squash merge records the merging account as author.
- The privacy hooks reject email addresses in commit messages, including `Co-authored-by` trailers.
- A controller image is published only by running `controller-image.yml` manually on `main`. Deployments pin its index digest after verifying the attestation.
- Every rollout restarts the controller. Afterwards, confirm it is in the mode it was in before: a live controller with an unchanged approval and passing checks returns to live mode by itself, and a dry one stays dry. Investigate any failed readiness check or `live-refused` alert, and confirm the restart caused no routing change.

## Before opening or updating a PR

Review [README.md](README.md), [user journeys](docs/USER_JOURNEYS.md), [onboarding](docs/ONBOARDING.md), [architecture](docs/ARCHITECTURE.md), and the [roadmap](docs/ROADMAP.md) against the proposed change. Update affected setup steps, commands, user journeys, onboarding, available features, and limitations in the same PR. Update the architecture diagrams whenever components, trust boundaries, deployment shapes, or external integrations change. When a security review is rerun, refresh the threat model and record new findings and decisions in the roadmap's security section. Check that each feature described as available works in the proposed version. Capture planned work in the roadmap and state what still needs real-world verification. Run the relevant tests and `python3 scripts/check_hygiene.py --mode repo` before opening the PR.
