---
name: cipool-onboard-repo
description: Onboard a project (GitHub repository) onto a running CIPool pool, switch it between the pool and GitHub-hosted runners, take it off again, or set how many pool runners each project may use. Use for "put REPO on CIPool", "move REPO back to hosted", "pause the pool for REPO", "add another project to the pool", "limit REPO to N runners", or a repository whose CI jobs should run on the shared workers.
---

# Onboard a project onto CIPool

A project uses the pool through one GitHub repository variable, `CI_RUNNER`, which CIPool writes. The workflow reads
it; CIPool flips it between a hosted label and the pool's labels. Onboarding is: make the workflow read the variable,
admit the repository, add it to the approved live scope, and let CIPool route it. Switching a project on or off
afterwards is one command and needs no workflow change.

Read the controller checkout's [AGENTS.md](../../AGENTS.md) and the [CIPool operations skill](../cipool-ops/SKILL.md)
first. Inspect the live controller read-only before changing anything (`cipool status`, `cipool repos`,
`cipool machines`). Run controller commands where the controller runs: on Kubernetes,
`kubectl -n NAMESPACE exec deploy/cipool -c cipool -- cipool ...`. Keep real repository, account and worker names out
of Git in public repositories; use `OWNER/REPO` and `WORKER` placeholders in anything you commit there.

## What only the owner can do

Stop and ask the owner for these. Name the exact repository and scope.

- Install the CIPool GitHub App on the account and select the repository (browser; the dashboard's
  **Connect GitHub** shows the permissions). A repository the App cannot see cannot be onboarded.
- Approve live mode for the new scope by typing or approving the `GO LIVE ...` phrase.
- Decide that the repository's workflows are trusted to run on shared workers (`--verify-workflow`).

Only private repositories are pooled. Fork pull requests never reach the pool.

## 1. Make the workflow read `CI_RUNNER`

Each job that may run on the pool uses this `runs-on`. It sends push, `workflow_dispatch` and same-repository
`pull_request` jobs to `CI_RUNNER` when CIPool has set it to a JSON label list, and everything else, or an unset
variable, to the hosted runner. Change the fallback label to the one the job uses today.

```yaml
runs-on: ${{ fromJSON(((github.event_name == 'push' || github.event_name == 'workflow_dispatch' || (github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository)) && startsWith(vars.CI_RUNNER, '[') && vars.CI_RUNNER) || '"ubuntu-24.04"') }}
```

`cipool workflow lint PATH` lists each job's `runs-on` as routed, routable or left alone, and
`cipool workflow patch PATH --write` rewrites plain `ubuntu-*` jobs to a narrower form that routes only push and
`workflow_dispatch`; extend it to the line above if same-repository pull requests should use the pool too. Keep on hosted runners any job that needs a Docker daemon (`services:`, `container:`,
`docker build`), secrets the shared workers must not see, or more CPU, memory or disk than a runner pod gets. Leave
those jobs with a static hosted `runs-on`. If `actionlint` checks the repository, add the pool labels
(`self-hosted`, `fleet`) to its `self-hosted-runner.labels`. Merge the workflow change before step 3.

## 2. Admit the repository

```sh
cipool discover                                   # the App must see the repository
cipool repo OWNER/REPO --enable --verify-workflow --max-slots 1 --priority 5
cipool router --repo OWNER/REPO                   # dry preview: what CIPool would write
```

`--max-slots` caps how many pool runners this repository may hold at once (0 means no cap beyond the workers'
slots). `--priority` (0-9, 9 first) only matters when several repositories wait for the same slot.

## 3. Add it to the approved live scope

Live mode covers only the repositories and workers listed in the controller's `[readiness]` table. Enabling a
repository that is not listed switches the running controller's live approval off. List every pooled repository:

```toml
[readiness]
repositories = ["OWNER/FIRST", "OWNER/REPO"]
workers = ["WORKER-A", "WORKER-B"]
```

Deploy the configuration (for a GitOps deployment, change its config file and release as usual), then on the
controller:

```sh
cipool readiness --configured                     # every required check must pass
cipool mode live --confirm-live 'GO LIVE OWNER/FIRST OWNER/REPO WORKER-A WORKER-B'   # owner's approval
```

The phrase lists every repository, then every worker, in configured order; `cipool readiness --configured` and the
dashboard's Settings page print it. Any change to `[readiness]` or `[runner]` needs a fresh readiness run and phrase:
a restarted controller with a stale approval starts in dry run and logs why.

## 4. Route it to the pool

CIPool is billing-aware: it moves an account's repositories to the pool when the account's remaining hosted minutes
fall to its `reserve`. To use the pool first and keep hosted runners only as the fallback when no worker is online,
set the reserve to the allowance:

```sh
cipool owner OWNER --reserve 2000                 # equal to the account's allowance: pool first
cipool router --apply --repo OWNER/REPO
gh variable get CI_RUNNER -R OWNER/REPO          # ["self-hosted","fleet"] means the pool
```

The reserve applies to every enabled repository of that account. To save the pool for when minutes run low, keep a
lower reserve instead.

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
| Pause the pool for one project | `cipool repo OWNER/REPO --disable` | CIPool restores hosted `CI_RUNNER` and starts no runner for it. Live mode stays on for the others. |
| Resume | `cipool repo OWNER/REPO --enable --verify-workflow` | Routed by the account's reserve again on the next router pass. |
| Remove for good | disable, then drop it from `[readiness] repositories` and re-approve | |
| Stop the whole pool | `cipool mode dry` | No runner starts and no routing is written. Restore variables as in [rollback](../../docs/guides/rollback-and-drain.md). |

## Control how many jobs run

- Total concurrency is the sum of the enabled workers' slots: `cipool machine WORKER --slots N`. On a Kubernetes
  worker, keep the runner namespace's pod quota equal to its slots.
- Per project: `cipool repo OWNER/REPO --max-slots N`.
- Order: a job moved up with `cipool prioritize JOB_ID`, then higher repository priority, then, within the same
  priority, the repository with fewer runners, oldest job first. A burst of jobs from one repository therefore cannot
  hold every slot while another repository waits. Jobs that do not fit wait in the queue and start as runners finish.
- A runner takes one job and is removed when the job ends, so its CPU and memory return to the worker at once.

`cipool queue` lists waiting jobs; the dashboard's Queue page shows why each one waits (`No free slot on a compatible
machine`, `repo cap of N slots reached`), from the `plan` in `/api/v1/state`.
