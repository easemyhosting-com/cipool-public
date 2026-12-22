# Job caches

Use the CIPool cache action in trusted private CI jobs that repeat an install or a Next.js build.
The action runs inside the job. GitHub Actions stores the archive for the calling repository.
The controller needs no cache token, persistent volume or shared worker directory.

## Enable a profile

After checkout and tool setup, before installing dependencies, add the step below.
Replace `REVIEWED_COMMIT_SHA` with the full SHA of a reviewed CIPool revision containing the action.
Disable overlapping setup-action caches for the same tool. Keep lockfile checks and all test steps.

```yaml
- name: Reuse dependency downloads
  uses: easemyhosting-com/cipool-public/actions/cache@REVIEWED_COMMIT_SHA
```

The default `auto` profile selects one dependency tool from the repository root. If several match,
set `with: { profile: pnpm }` or another explicit profile. Missing inputs or tools skip caching.
Next.js 16.3 and later enable Turbopack filesystem caching for builds by default. On earlier
versions that support it, enable `experimental.turbopackFileSystemCacheForBuild: true` in the
Next.js configuration. Confirm a cold build writes `.next/cache/turbopack` before opting in.

For a Next.js Turbopack job, also add this after installing dependencies and before the build.

```yaml
- name: Reuse Next.js compiler data
  uses: easemyhosting-com/cipool-public/actions/cache@REVIEWED_COMMIT_SHA
  with:
    profile: next
```

| Profile | Root inputs | Saved files |
| --- | --- | --- |
| npm | package-lock.json and package.json | npm content store only |
| pnpm | pnpm-lock.yaml and package.json | pnpm store |
| pip | requirements.txt | pip download and wheel cache |
| go | go.sum and go.mod | Go module cache |
| next | package.json, JS lockfiles and detected build configuration | .next/cache/turbopack |

Use pinned requirements and verified downloads. The dependency profiles direct subsequent installs
to job-local paths under the runner temporary directory. Tool configuration that overrides those
paths may cause a miss. Nested projects and custom output directories require separate support.

## Reuse and retention

Only private branch pushes and default-branch manual runs on self-hosted Linux qualify.
Bot actors, Dependabot branches, tags and pull-request events skip the action. Review everyone
who can push. Avoid privileged release jobs and builds that embed secrets or sensitive data.
GitHub can let a fork PR read base-branch caches even if this action skips that PR.

A key includes repository ID, OS, architecture, tool versions, profile, input checksums and the UTC date
the job started. A job restores today's entry, or the identical key from yesterday. If neither exists, for
example after a lockfile change, the `npm`, `pnpm` and `go` profiles restore an entry with the
same tool versions, and the install downloads only what is missing. GitHub tries today's entries before yesterday's and
takes the newest within a date. It searches the current branch for both dates before the default branch, so a branch's
older entry can win over a newer one on `main`. The `pip` and `next` profiles need an
exact match: pip also caches wheels it built, which can depend on options in the requirements file.
Only a job that restored nothing saves a new snapshot, after it succeeds. The first successful writer wins. Concurrent cold
jobs may all miss. Run a normal default-branch build early so other branches can restore it under
[GitHub cache access rules](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching).
Sibling branches cannot read each other's caches. Each repository and account warms independently.

A snapshot is reused on the UTC date it was saved and the next one, so for at most 48 hours. Restoring
any snapshot does not save it again, so its contents cannot be carried forward. After a lockfile change, jobs
keep downloading the changed packages until the window ends. The first job after the window saves a fresh one. The `matched-key` output shows which key restored, and `cache-hit`
is true only for today's exact key, false for any other restore and empty on a miss. GitHub controls physical retention, quotas,
eviction and any storage charges. Review usage in **Actions → Caches** and remove obsolete
`cipool-v1-` and `cipool-v2-` entries there. Removing the step stops reuse. No automated deletion runs.

## Check a rollout

Run two compatible trusted builds on fresh workers within the reuse window. Check the cache action's
post-job save on the first and restore on the second. A third build two UTC dates later should miss and save. Compare total job time including transfers.
After a lockfile change, verify that `npm`, `pnpm` and `go` restore the older entry, that `pip` and `next` miss, and that the job still succeeds. Keep the profile only if it saves time. No build or test is
skipped on a hit. The first cold Next.js build can still print a missing-cache warning.
