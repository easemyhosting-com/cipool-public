---
name: cipool-onboard-repo
description: Onboard a project (GitHub repository) onto a running CIPool pool, switch it between the pool and GitHub-hosted runners, take it off again, or set how many pool runners each project may use. Use for "put REPO on CIPool", "move REPO back to hosted", "pause the pool for REPO", "add another project to the pool", "limit REPO to N runners", or a repository whose CI jobs should run on the shared workers.
---

# Onboard a project onto CIPool

A project uses the pool through one GitHub repository variable, `CI_RUNNER`, which CIPool writes. The workflow reads
it; CIPool flips it between a hosted label and the pool's labels. Onboarding is: make the workflow read the variable,
admit the repository, add it to the approved live scope, and let CIPool route it. Switching a project on or off
afterwards is one command and needs no workflow change.

Read the target controller checkout's `AGENTS.md` and the [CIPool operations skill](https://github.com/easemyhosting-com/cipool-public/blob/main/skills/cipool-ops/SKILL.md)
first. Inspect the live controller read-only before changing anything (`cipool status`, `cipool repos`,
`cipool machines`). Run controller commands where the controller runs: on Kubernetes,
`kubectl -n NAMESPACE exec deploy/cipool -c cipool -- cipool ...`. Keep real repository, account and worker names out
of public files, commits and PR text; use `OWNER/REPO` and `WORKER` placeholders.

## What only the owner can do

Stop and ask the owner for these. Name the exact repository and scope.

- Install the CIPool GitHub App on the account and select the repository (browser; the dashboard's
  **Connect GitHub** shows the permissions). A repository the App cannot see cannot be onboarded.
- Approve live mode for the new scope by typing or approving the `GO LIVE ...` phrase.
- Decide that the repository's workflows are trusted to run on shared workers (`--verify-workflow`).

## Repositories on another account

CIPool can serve repositories from multiple participating GitHub accounts through one controller and one GitHub App.
The App owner makes it public when other account owners need to install it. Each participating account owner installs
that App separately, selects only the intended private repositories, and authorizes billing for their own account.
Personal accounts approve the separate `Plan: read` sign-in or explicitly choose estimate mode. An organization owner
approves the installation permissions and sets the organization's allowance because CIPool cannot read its plan.
Never reuse one account's billing authorization for another.

Before adding a repository, confirm its owner and selected account in the controller with `cipool app status`,
`cipool auth check`, and `cipool repos`. Confirm the repository is private and belongs to the intended trust domain.
For another account, review its billing source and allowance independently. Before discovery, inspect the controller's
effective configuration file read-only (normally `~/.config/cipool/config.toml`, unless overridden by `CIPOOL_CONFIG`
or `--config`). Confirm the top-level `auto_enable_private` is false or omitted (the default is false).
When true, discovery can auto-enable personal private repositories.
`auto_enable_private` is a configuration option, not a `cipool settings` key. Keep discovered repositories disabled
until their workflows, worker compatibility, and access scope have been reviewed.
The account installation and billing steps are documented in the
[GitHub App and billing guide](https://github.com/easemyhosting-com/cipool-public/blob/main/docs/guides/github-app-and-billing.md).

Only private repositories are pooled, and CIPool provisions runners only for push, `workflow_dispatch` and
`schedule` jobs from the repository itself (controllers released before scheduled runs were pooled start none for
`schedule`, so update the controller first). GitHub may still hand any matching queued job to a runner that already exists, so keep
pull request and fork jobs off the pool labels in every workflow (step 1) and use GitHub's own fork-PR approval
settings.

## 1. Make the workflow read `CI_RUNNER`

Each job that may run on the pool uses this `runs-on`. It sends push, `workflow_dispatch` and `schedule` jobs to `CI_RUNNER`
when CIPool has set it to a JSON label list, and everything else, or an unset variable, to the hosted runner. Change
the fallback label to the one the job uses today.

```yaml
runs-on: ${{ fromJSON(((github.event_name == 'push' || github.event_name == 'workflow_dispatch' || github.event_name == 'schedule') && startsWith(vars.CI_RUNNER, '[') && vars.CI_RUNNER) || '"ubuntu-24.04"') }}
```

If the operator wants priority and worker choices to apply to one exact job or PR, use `cipool workflow patch PATH --exact`
instead: it shows the change, and `cipool workflow patch PATH --exact --write` makes it. It needs a controller that supports [per-job labels](../../docs/REFERENCE.md#exact-job-targeting); an older one
leaves such jobs waiting.

Do not route `pull_request` jobs, including same-repository ones, to the pool: CIPool starts no runner for them, so
such a job waits unless GitHub hands it to a runner started for another job.
`cipool workflow lint PATH` lists each job's `runs-on` as routed, routable or left alone, and
`cipool workflow patch PATH --write` rewrites plain `ubuntu-*` jobs to an equivalent form. Keep on
hosted runners any job that needs a Docker daemon (`services:`, `container:`, `docker build`), secrets the shared
workers must not see, or more CPU, memory or disk than a runner pod gets. Leave those jobs with a static hosted
`runs-on`. If `actionlint` checks the repository, add the pool labels (`self-hosted`, `fleet`) to its
`self-hosted-runner.labels`. Merge the workflow change before step 3.

## 2. Add it to the approved live scope

Live mode covers only the repositories and workers listed in the controller's `[readiness]` table. Enabling a
repository that is not listed switches the running controller's live approval off, so list it first, while it is
still disabled:

```toml
[readiness]
repositories = ["OWNER/FIRST", "OWNER/REPO"]
workers = ["WORKER-A", "WORKER-B"]
```

A `[runner]` change alone keeps the pool live on the approved settings until the owner approves the new ones (`cipool mode runner`).
This needs a controller that has started once in live mode, on a version with this feature, with the approved settings. Before that, a
`[runner]` change ends live mode like a `[readiness]` change.
Changing `[readiness]` voids the saved approval, so the controller restarts in dry run, and dry run
does not reap runners. Deploy only when no runner exists at all, starting and idle ones included: every worker's
runner namespace has no pods (`kubectl -n cipool-runners get pods`), or no `label=cipool=1` container runs on a Docker
worker. Otherwise drain first ([rollback and drain](https://github.com/easemyhosting-com/cipool-public/blob/main/docs/guides/rollback-and-drain.md)). Then deploy the configuration (for a GitOps
deployment, change its config file and release as usual).

## 3. Admit the repository and go live

```sh
cipool discover                                   # the App must see the repository
cipool repo OWNER/REPO --enable --verify-workflow --max-slots 1 --priority 5
cipool readiness --configured                     # every required check must pass
cipool mode live --confirm-live 'GO LIVE OWNER/FIRST OWNER/REPO WORKER-A WORKER-B'   # owner's approval
```

`--max-slots` caps how many pool runners this repository may hold at once (0 means no cap beyond the workers'
slots). `--priority` (0-9, 9 first) only matters when several repositories wait for the same slot. The phrase lists
every repository, then every worker, in configured order; `cipool readiness --configured` and the dashboard's
Settings page print it. A restarted controller whose approval no longer matches starts in dry run and logs why.

## 4. Route it to the pool

CIPool is billing-aware: it moves an account's repositories to the pool when the account's remaining hosted minutes
fall to its `reserve`. Check that `cipool status` shows the account's usage; while it reads `?`, CIPool holds the
current routing. Pooling a repository from a new account also needs that account's billing access (or
`usage_mode = estimate`), as in [GitHub App and billing](https://github.com/easemyhosting-com/cipool-public/blob/main/docs/guides/github-app-and-billing.md). To use the
pool first, set the reserve to the allowance:

```sh
cipool owner OWNER --reserve 2000                 # equal to the account's allowance: pool first
cipool router --repo OWNER/REPO                   # preview: target fleet
cipool router --apply --repo OWNER/REPO
gh variable get CI_RUNNER -R OWNER/REPO          # ["self-hosted","fleet"] means the pool
```

The reserve applies to every enabled repository of that account. To save the pool for when minutes run low, keep a
lower reserve instead. While allowance remains and no worker is online, CIPool routes hosted. Once the allowance is
used up, `pool_without_worker` decides (default `always`: the pool, queued, with an alert); see
[routing settings](https://github.com/easemyhosting-com/cipool-public/blob/main/docs/REFERENCE.md#routing-settings).

## 5. Verify on real jobs

Trigger one small job (`gh workflow run ... -f ...` or a push), then confirm:

- `cipool queue` shows the job and a runner name; the job view in GitHub names a `cipool-WORKER-...` runner.
- The runner pod or container exists while the job runs and is gone shortly after it ends.
- The job's conclusion is the same as on hosted runners. An eviction or out-of-memory kill means the runner's
  memory, CPU or scratch disk (`[runner] tmpfs_size`) is too small for this project: raise it or keep that job hosted.

Report what ran on the pool and what was only simulated.

## Switch a project on or off

| Goal | Command | Effect |
|---|---|---|
| Pause the pool for one project | `cipool repo OWNER/REPO --disable`, then `gh variable delete CI_RUNNER -R OWNER/REPO` | CIPool starts no runner for it and stops writing its `CI_RUNNER`; with the variable gone, its workflows use their hosted fallback. Recovery is manual: follow the waits and re-checks in [Roll back a repository](https://github.com/easemyhosting-com/cipool-public/blob/main/docs/guides/rollback-and-drain.md#roll-back-a-repository). Live mode stays on for the others. |
| Resume | `cipool repo OWNER/REPO --enable --verify-workflow` | Routed by the account's reserve again on the next router pass. If the repository was already disabled when the current approval was given, CIPool leaves live mode until you run `cipool readiness --configured` and confirm the phrase again. |
| Remove for good | disable, then drop it from `[readiness] repositories` and re-approve | |
| Stop the whole pool | `cipool mode dry` | No runner starts and no routing is written. Restore variables as in [rollback](https://github.com/easemyhosting-com/cipool-public/blob/main/docs/guides/rollback-and-drain.md). |

## Control how many jobs run

- Total concurrency is the sum of the enabled workers' slots: `cipool machine WORKER --slots N`. On a Kubernetes
  worker, keep the runner namespace's pod quota equal to its slots.
- Per project: `cipool repo OWNER/REPO --max-slots N`.
- Order: a choice made with `cipool prioritize` (job, then PR branch, repository, profile), then higher repository priority, then, within the same
  priority, the repository with fewer runners, oldest job first. A burst of jobs from one repository therefore cannot
  hold every slot while another repository waits. Jobs that do not fit wait in the queue and start as runners finish.
- A runner takes one job and is removed when the job ends, so its CPU and memory return to the worker at once.

`cipool queue` lists waiting jobs; the dashboard's Queue page shows why each one waits (`No free slot on a compatible
machine`, `repo cap of N slots reached`), from the `plan` in `/api/v1/state`.
