# Roll back or drain a worker

For the owner who wants to stop pooling a repository or remove CIPool, and for a machine keeper who needs to take
a worker offline without breaking running jobs.

> **Verification.** On 2026-12-07 a rootless Docker canary finished an active job after drain, with no
> new runner on that worker. The operator deleted `CI_RUNNER`, verified its absence and observed a new
> run start without a pool runner. The [offline rehearsals](../ROADMAP.md#offline-rehearsals-2026-12-18)
> simulate Kubernetes drain and a delayed write arriving after a manual restore and controller restart.
> Both scenarios still need separate real-service checks.

## Before you start

- CLI access to the controller. In Docker Compose, use the `cip` helper from
  [Onboarding](../ONBOARDING.md#1-deploy-the-controller); with the published image, `docker exec cipool cipool`;
  on Kubernetes, `kubectl -n cipool exec deployment/cipool -c cipool -- cipool`. The `cipool` commands below
  stand for whichever of these applies.
- For repository rollback: the `gh` CLI signed in with write access to the repository's variables.
- For worker cleanup: a shell on each worker.

## Drain a worker

Select **Drain** on **Workers**, or run:

```sh
cipool machine NAME --disable
```

This pauses new runner launches on that worker, preserves its slot settings, and lets running jobs finish. GitHub
can still assign a job to a runner that was already registered and waiting. Keep the host online until the
dashboard shows no tracked runners and the worker has no running cipool containers. If the worker is unreachable,
confirm container state on the host before shutdown. The row shows Draining until no tracked runners remain.

In live mode the next cleanup pass checks for unassigned runners and retires them when safe. Choose **Resume**
or run `cipool machine NAME --enable` to return an unchanged worker to its current approved scope. Dispatch
waits for a fresh worker probe. Add new machines with **Workers → Add worker** and review them in dry run
before expanding the live scope. Before restarting the controller, resume approved workers or update the scope
and repeat readiness. Startup requires every listed worker to be enabled.

On the worker, run `docker` as its `cipool` login, which reaches the same daemon the controller uses:

```sh
sudo -u cipool -H docker ps --filter label=cipool=1                          # rootful or rootless Linux worker
sudo -u cipool -H docker --context cipool-rootless ps --filter label=cipool=1  # rootless, naming the context
sudo -u cipool -H env PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin docker ps --filter label=cipool=1  # macOS worker
```

On a rootful worker that is the system daemon. On a rootless worker it is the login's own daemon, which its
current Docker context `cipool-rootless` (`unix:///run/user/UID/docker.sock`) selects; a bare `docker` from
another account asks the system daemon, finds nothing and leaves the runners running. On a macOS worker it is
the login's own colima VM, with Homebrew's `docker` on the path (`/usr/local/bin` on Intel Macs), as the
bootstrap script runs it. If you set `CIPOOL_WORKER_USER` when preparing the worker, use that login instead.

Use **Resume worker** or `cipool machine NAME --enable` when the worker is available again.

A worker that goes silent can also be drained automatically when `auto_unblock` is `reap`
([Worker health](../REFERENCE.md#worker-health)).

## Switch back to dry run

Select **Switch to dry run** on **Settings** (no confirmation is needed), or run `cipool mode dry`. This blocks new
live work: no runner starts and no variable writes. A GitHub or Docker operation already in flight may finish.
`CI_RUNNER` keeps its last value, so repositories that the router moved to the pool stay there until you delete it.

Dry run does not reap or unblock runners. Drain every worker and wait until no tracked runners remain before
switching a live controller to dry run, restarting it, or upgrading it. On restart, a saved live mode is parked in
dry run and returns only when the scoped readiness report passes. A disabled listed worker is skipped, and a
Kubernetes worker busy with its own runner is held out of placement until its probe passes, so neither keeps the
controller dry. If runners were still tracked, the
`live-parked-runners` alert opens. Clean up by hand: on the worker, list containers as shown in
[Drain a worker](#drain-a-worker) and run `docker rm -f -v NAME` for each, then remove the matching self-hosted
runners under the repository's **Settings** > **Actions** > **Runners** in GitHub. The runner rows stay in
**Stopping** until the first reap after live mode returns; no new runner starts in dry run.

### Recover after permanent Docker daemon loss

If the approved daemon was destroyed, a replacement cannot prove that the old runner is gone. CIPool refuses
to transfer its reservation to another daemon. Restore the original daemon for ordinary cleanup whenever possible.
A timeout, an empty replacement daemon or a changed Docker context is insufficient evidence of destruction.

1. Confirm with the host operator that the old daemon, containers and data store are permanently gone and
   cannot restart. Check that assigned jobs have ended and remove the matching registration in GitHub.
2. Explicitly choose dry mode to cancel pending live retries. Drain the affected worker. Match the exact
   runner and worker names to the tracked reservation in the dashboard.
3. For each affected reservation, substitute the same two names in the arguments and confirmation below.

```sh
cipool mode dry
cipool machine WORKER --disable
cipool retire-runner RUNNER --worker WORKER --confirm 'DAEMON DESTROYED WORKER RETIRE RUNNER'
```

CIPool checks for outstanding launch clients and launch windows. A runner whose job GitHub reported completed has no
launch window left to wait for; every other check still applies. For a repository runner it verifies the private
repository ID and registration absence, then checks GitHub for completion of locally unfinished jobs. Missing
evidence keeps the reservation. An orphan with no repository or registration ID relies on the operator's
destruction confirmation alone for external cleanup. The command marks the local reservation gone and records
a decision. It sends no worker commands or GitHub writes. The worker remains drained and the controller stays dry.

Verify the replacement worker's identity, access and isolation before re-enabling it in dry mode. Run full
readiness and obtain fresh owner approval before returning to live. This recovery path has simulated coverage only.

## Roll back a repository

```sh
cipool repo OWNER/REPO --disable              # stop the router writing CI_RUNNER for this repository
gh variable delete CI_RUNNER -R OWNER/REPO    # workflows fall back to ubuntu-latest
```

Disable the repository first. While it is enabled and the controller is live, the next router pass finds the
variable missing and writes it again. The router re-checks the repository's enabled state before each GitHub write and starts no write later than half a
router interval into a cycle. A request that passed its last check before you disabled the repository can still
finish. Its credential lookup can take up to 155 seconds when a GitHub App token must be renewed (three 15-second
signing calls, three 30-second token requests and a 20-second `gh` fallback), and the request itself has a 30-second
network timeout, so it normally ends within 185 seconds. That timeout applies to each network operation, so a
response that keeps trickling in can take longer. Wait at least 185 seconds or one router interval
(`router_interval_s`, 600 seconds by default), whichever is longer, then check that `gh variable list -R OWNER/REPO`
still shows no `CI_RUNNER`, and delete it again if it does. This check cannot prove that no write is still in flight, because a response that keeps trickling in can outlast the wait. Repeat the check after another router interval, with the controller stopped, and delete the variable again if it has come back. Restart the controller afterwards, before running `cipool status`, because the stopped controller cannot answer it. While the controller is stopped, check only the variable and the runner pods (`gh variable list` and `kubectl -n cipool-runners get pods`, or the runner containers on a host worker). Run `cipool status`, `cipool machines` and the dashboard checks after the controller is started again.

Workflows written to the `CI_RUNNER` contract run on their hosted runner when the variable is unset. A routing
change applies to new jobs only. A job already queued for the pool stays queued: re-run only failed or cancelled
jobs with `gh run rerun --failed`. Whether a re-run reads the new variable value is still to be confirmed against
live GitHub.

## Remove CIPool

```sh
cipool mode dry                                         # prevent new runner starts and variable writes
systemctl disable --now cipool cipool-maintain.timer    # stop the controller before touching CI_RUNNER
gh variable delete CI_RUNNER -R OWNER/REPO              # per repo: workflows fall back to ubuntu-latest
D="sudo -u cipool -H docker"                            # on each worker; rootless and macOS: see Drain a worker
ids=$($D ps -aq --filter label=cipool=1); [ -z "$ids" ] || $D rm -f $ids
# optional: uninstall the GitHub App from each account, delete ~/.config/cipool/app
```

Stop the controller before deleting `CI_RUNNER`. A GitHub request sent before shutdown may still land after the
delete. Repeat the variable checks and delete any recreated variable using the waits in
[Roll back a repository](#roll-back-a-repository). Delayed writes still need the live canary in the
[roadmap](../ROADMAP.md). For a Docker Compose controller, replace the `systemctl` line with `docker compose --env-file "$E" down` from
`deploy/docker`; the named volumes stay until you remove them. For the published image, use `docker rm -f cipool`. For a Kubernetes controller, use
`kubectl -n cipool scale deployment/cipool --replicas=0`, then wait for the controller pod to terminate before
deleting `CI_RUNNER`, because `scale` returns without waiting:
`kubectl -n cipool wait --for=delete pod -l app.kubernetes.io/name=cipool --timeout=300s`. If Flux or another GitOps tool manages the deployment, suspend that reconciliation first, or it restores the replicas.
On a Kubernetes namespace worker, runner pods carry the label `cipool=1`:
`kubectl -n cipool-runners delete pod -l cipool=1`. To cut off the App everywhere at once, delete it in its
settings ([rotation and revocation](../GITHUB_APP.md#rotation-and-revocation)).

## Verify

Removal checks with the controller stopped

- `gh variable list -R OWNER/REPO` no longer lists `CI_RUNNER`, and a fresh run of the workflow uses a
  GitHub-hosted runner (the job view names it).
- `sudo -u cipool -H docker ps --filter label=cipool=1` prints nothing on each worker (rootless and macOS
  variants under [Drain a worker](#drain-a-worker)).
- On a Kubernetes worker, `kubectl -n cipool-runners get pods` shows no runner pods.

Drain checks with the controller running

- **Workers** shows no tracked runners on the drained worker, and `cipool status` reports dry run.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| A job started on a drained worker | A runner that was already registered and waiting took it. Let it finish, then check again. |
| The drained worker is unreachable | The dashboard cannot see its containers. Check `sudo -u cipool -H docker ps --filter label=cipool=1` on the host before shutting it down ([rootless and macOS](#drain-a-worker)). |
| A job stays queued after rollback | It was queued for the pool before the variable changed. Cancel it and re-run with `gh run rerun --failed`. GitHub cancels self-hosted jobs after 24 hours in the queue. |
| The controller host is down | Routing pauses, `CI_RUNNER` keeps its last value, and registered runners finish their jobs. Delete the variable by hand or start the controller elsewhere. |
| A runner is stuck | Run `cipool health`, then `cipool unblock RUNNER` in live mode ([Worker health](../REFERENCE.md#worker-health)). |
