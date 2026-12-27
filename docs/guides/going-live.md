# Going live

For the owner, after the dry-run acceptance, who wants one real job to run on the pool. Live mode starts runners
and writes `CI_RUNNER`, so it needs the owner's explicit approval. Start with one private canary repository and
one worker, and keep the [rollback](rollback-and-drain.md) steps at hand.

> **Verification.** CIPool started, ran, and cleaned up real ARM64 jobs in a private canary on two K3s workers
> and a rootless Docker worker.
> The jobs explicitly requested their worker labels. The controller returned to dry run afterward.
>
> A watched canary on 2026-12-07 also confirmed the routing-variable write and rollback: the router wrote
> `CI_RUNNER`, the rollback deleted it and read it back as absent, and the follow-up run started without a pool
> runner. A canary job finished after its worker was drained, and no new runner started on that worker.
> A private remote fixture, the Docker network and effective-limit checks, delayed-write and restart recovery,
> and the remaining Phase 1 acceptance items are still open.

Full readiness checks registry access by pulling the pinned digest on the verified rootless Docker daemon.
Success and registry failure were checked on a disposable local rootless daemon. Verify the selected worker and its registry before a canary. Kubernetes
namespace workers get pull evidence from the readiness probe pod.
Docker approval also records the Unix socket and daemon ID. If the service selects a different daemon on
restart for a worker that was in use, it stays dry. Other restarts recheck the saved approval. A listed worker that is disabled is skipped and
stays out of placement until it is enabled and passes its own check. A Kubernetes worker whose own runner is still
busy, and whose only blocking checks are therefore unknown, is held out of placement and rejoins when its check
passes. A worker that was already waiting for its check before the restart, for example because its daemon changed, stays
out of placement and does not hold back the others. Live mode then returns without a new confirmation, even if no
other worker is left. A failed check on a worker that was in use, or an unknown check elsewhere, keeps the
controller dry as before. A changed `[runner]` waits for your approval in Settings while the pool runs on the approved
settings ([details](../REFERENCE.md#changing-runner-while-live)). After a restart the router waits for the first worker check and holds
existing routing for at most one cycle. The next cycle routes on recorded worker health even if no check has finished. Drain before replacing a daemon. Repeat readiness and obtain fresh owner approval after
replacement or when upgrading from an approval without a Docker identity. These checks have simulated coverage.
Use the checklist to prepare the canary in dry run.

## Before you start

Run the controller's `cipool` commands below inside the controller: `cip` on Docker Compose
([helper](controller-docker-compose.md)), `docker exec cipool cipool` for the published image, or
`kubectl -n cipool exec deployment/cipool -c cipool -- cipool` on Kubernetes. `cipool workflow` only reads and
edits files in your repository checkout and can run anywhere cipool is installed.

Do not go live until every item holds:

- [ ] Dry-run acceptance is done: repository and billing access return 200 for each account, each worker's
      connection check passes (SSH and Docker for Docker workers; pod create and attach for Kubernetes workers), and
      the dispatch preview respects slot limits and worker drain ([Onboarding](../ONBOARDING.md#9-review-in-dry-run)).
- [ ] The canary is a private repository you control, with every workflow reviewed (next section).
- [ ] A verified runner image is pinned by digest under `[runner]` (below).
- [ ] Each worker can pull that image. Docker workers: a public package, or a GHCR login with only
      `read:packages` as the worker's `cipool` login. Kubernetes workers: a public package only; the runner
      namespace holds no Secrets, image pull secrets included ([threat model](../security/THREAT_MODEL.md#kubernetes-pod-worker-backend)).
- [ ] Kubernetes workers: the runner namespace enforces restricted Pod Security, binds the CIPool runner pod policy,
      and has a default-deny NetworkPolicy that allows only DNS and public HTTPS; the worker sets `egress_gate` to a
      listening egress fixture; the worker kubeconfig can manage only pods there ([namespace setup](../KUBERNETES.md#kubernetes-namespace-as-a-worker)).
- [ ] Set the approved repository, workers (rootless Linux Docker or Kubernetes namespaces) and listening egress fixtures in
      [the live profile](../REFERENCE.md#live-mode-and-startup). Run `cipool readiness --configured` and resolve every
      required failure or unknown. Live entry and restart use these same checks.
- [ ] Recommended on shared hosts: `read_only_root = true` and a `network` with egress firewall rules
      ([runner hardening](../DOCKER.md#runner-hardening)). Run the canary with both on.
- [ ] The owner has approved going live.

During the approved live canary, drain the worker while a canary job is running. Verify that CIPool starts
no new runners there and that the job finishes before the worker is taken offline. Check slot sharing across
accounts and repositories before expanding live use beyond the canary.

## Check an isolated canary fixture

Use a new private repository with no other workflows, secrets, environments or untrusted writers.
From the CIPool checkout, copy [the canary template](../../templates/canary.yml) into the empty fixture
as its only file, `.github/workflows/canary.yml`. Commit it on the default branch. Review the commit
and record its full ID independently. Run this local check from the CIPool checkout with a Git version
that supports `--no-lazy-fetch`:

```sh
python3 scripts/check_canary.py /path/to/fixture FULL_REVIEWED_COMMIT_ID
cipool workflow lint /path/to/fixture/.github/workflows/canary.yml
```

The template is already routed. Expect one `routed` line. Skip the patch example below and keep
`canary.yml` as the fixture's only file. Lint reads the working copy and classifies lines only.

The Git check compares the fixture's local HEAD and committed file mode, path and contents against the template.
It ignores uncommitted changes. It cannot verify GitHub visibility, refs, permissions, pending jobs or runner
access. Check those in GitHub separately. Restrict dispatch to the reviewed default branch and trusted
operators. Check all branches and tags for other jobs that could match the labels. Stop if the revision
changes, another workflow appears, or the scope is uncertain. Drain existing runners before investigating.

The workflow runs only on manual dispatch. It requests no token permissions, checks out no code and sleeps
for 90 seconds to allow a drain observation. With the routing variable absent, first verify a hosted run.
After the readiness checks and owner approval, record a separate pool run, its assignment and cleanup.
During rollback, verify a **new** hosted run and track previously queued jobs separately. A local match
never authorizes live mode.

## Make a repository routable

A workflow job reads its target from the `CI_RUNNER` repository variable. With the variable unset it stays on its
hosted runner. For an existing project with a workflow named `ci.yml`, the following example routes trusted
pushes and leaves pull requests hosted. Use it outside the isolated fixture.

```sh
cipool workflow lint .github/workflows/ci.yml           # each runs-on line: routed, routable or left alone
cipool workflow patch .github/workflows/ci.yml          # preview the one-line change
cipool workflow patch .github/workflows/ci.yml --write  # apply it
```

Merge any patch before review. For both an existing project and the fixture, review every workflow in the repository that can request the pool labels, because an
available runner can take any matching job in that repository. Only then mark it verified:

```sh
cipool repo OWNER/CANARY --enable --verify-workflow
```

## Pin the runner image

Take the digest from the `runner-image` workflow's job summary and pin it:

```toml
[runner]
image = "ghcr.io/OWNER/REPOSITORY-runner@sha256:DIGEST"
entrypoint = "/usr/local/bin/cipool-runner"
uid = 1001
gid = 1001
```

The image is GitHub's official runner plus a stdin entrypoint. It lacks most of `ubuntu-latest`'s tools, `sudo`
cannot work, and there is no Docker socket, so workflows may need setup steps
([what the image does not have](../DOCKER.md#what-the-image-does-not-have)). Any other image must meet the same
contract and needs the owner's approval ([Runner image required for live mode](../REFERENCE.md#runner-image-required-for-live-mode)).

## Run the canary

The gate requires the approved repositories and workers to be the only enabled ones. A scope may list several
repositories (`[readiness] repositories = [...]`); to add a project later, follow the
[onboarding skill](https://github.com/easemyhosting-com/cipool-public/blob/main/skills/cipool-onboard-repo/SKILL.md). Check the `use` column in
`cipool repos` and `cipool machines`. When every required check passes, use the owner's explicit approval
to confirm the same scope in the CLI or Settings.

```sh
cipool auth check
cipool repos                                  # then: cipool repo OWNER/OTHER --disable for each other one
cipool machines                               # then: cipool machine OTHER --disable for each other one
cipool machine WORKER --enable --slots 1      # one worker only
cipool router --repo OWNER/CANARY             # dry-run preview: target must read fleet
cipool readiness --configured
cipool mode live --confirm-live 'GO LIVE OWNER/CANARY WORKER'   # or type the phrase in Settings
cipool router --apply --repo OWNER/CANARY
```

The router decides per account, and `--repo` only limits which repository it shows and writes. While the
account's remaining allowance (`left`) is above its `reserve`, or no enabled worker is online while allowance remains, the
target is `hosted` and the canary stays on GitHub-hosted runners. Raising the reserve cannot change that while no
worker is online, so first confirm that `cipool machines` shows `WORKER` online, which needs the enabled worker to
pass the running service's probe. Only then, to send the canary to the pool while `left` is above `reserve`, note the
current `reserve`, raise it above `left` (`cipool owner OWNER --reserve N`), repeat the preview until it reads
`fleet`, and set the reserve back after the drill.

Run a trusted workflow in the canary, then confirm in the GitHub job view that a CIPool runner ran it. Runner
containers are named `cipool-WORKER-ID`, and each runner carries the label `m-WORKER`.

## Rollback drill

Do this right after the canary, while you watch:

```sh
cipool mode dry
cipool repo OWNER/CANARY --disable
gh variable delete CI_RUNNER -R OWNER/CANARY
```

A variable write already in flight normally ends within 185 seconds, so after 185 seconds or one router interval,
whichever is longer, check that `gh variable list -R OWNER/CANARY` shows no `CI_RUNNER` ([details](rollback-and-drain.md#roll-back-a-repository)). This check cannot prove that no write is still in flight, so repeat it after another router interval with the `cipool` controller stopped on the host or deployment, and delete `CI_RUNNER` again with `gh variable delete CI_RUNNER -R OWNER/CANARY` if it has come back. Then start the controller again, still in dry mode, before the `cipool status` checks in the Verify section, because the drill stops the controller and the status and dashboard commands need it running. While the controller is stopped, check only the variable and the runner pods (`gh variable list` and `kubectl -n cipool-runners get pods`, or the runner containers on a host worker). Run `cipool status`, `cipool machines` and the dashboard checks after the controller is started again.
Start a fresh run and confirm it uses a GitHub-hosted runner. Record both results in the roadmap.

## Verify

- The canary job ran on a CIPool runner, and `sudo -u cipool -H docker ps --filter label=cipool=1` on the worker is
  empty afterwards ([rootless and macOS workers](rollback-and-drain.md#drain-a-worker)). On a Kubernetes namespace worker, `docker ps` cannot see the runner pod: run `kubectl -n cipool-runners get pods` instead and confirm no runner pod remains.
- **Activity** shows the routing decision, and no `spawn-failed` alert is open.
- After the drill, `cipool status` reports dry run and a fresh run used a hosted runner.

Still to confirm against live GitHub, so watch for them during the canary: whether billing `quantity` is already
multiplied for Windows and macOS, the image's stdin bootstrap with a repository-level just-in-time runner in
group 1, whether `gh run rerun --failed` picks up a changed `CI_RUNNER`, and the self-hosted minute policy
([full list](../REFERENCE.md#items-to-verify-live-they-cannot-be-proven-without-real-github)).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| **Go live** is unavailable or refused | Review the next action in Settings or run `cipool readiness --configured` on the controller. Check `[runner]` and `[readiness]` first. |
| A `spawn-failed` alert names the worker | The launch failed. Common causes: the worker cannot pull the image (no GHCR login), the `network` does not exist on that worker, or an image older than this version under `read_only_root` ("Read-only file system"). |
| A `spawn-failed` alert names a repository | GitHub refused or failed the repository or runner registration check; the alert shows the HTTP status. CIPool tries again on the next tick, and the alert clears when a runner for that repository starts. If it stays open, check that the credential CIPool uses for that account (`cipool auth status`) can reach the repository. |
| The job stays queued | The repository is not enabled and verified, its variable was not written, or no compatible worker has a free slot. **Queue** shows the reason. |
| `sudo apt-get install` fails in a job | Runners use `no-new-privileges`. Use setup actions that install into the tool cache. |
| `container:` jobs, `services:` or `docker build` fail | Runners have no Docker socket. Keep those jobs hosted. |
| Writes fail with "No space left on device" | For Docker disk scratch check free space on the daemon host. With memory scratch, a mount hit `tmpfs_size` or the memory limit. Raise `memory` and `tmpfs_size` together. |
