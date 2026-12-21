# Daily job caches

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

A key includes repository ID, OS, architecture, tool versions, profile, input checksums and UTC date
at restore time. The first successful writer seeds an immutable snapshot. Concurrent cold jobs may
all miss. Run a normal default-branch build early in the day so other branches can restore it under
[GitHub cache access rules](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching).
Sibling branches cannot read each other's caches. Each repository and account warms independently.

At UTC midnight new lookups stop using yesterday's entries. GitHub controls physical retention, quotas,
eviction and any storage charges. Review usage in **Actions → Caches** and remove obsolete
`cipool-v1-` entries there. Removing the step stops reuse. No automated deletion runs.

## Check a rollout

Run two compatible trusted builds on fresh workers on the same UTC day. Check the cache action's
post-job save on the first and restore on the second. Compare total job time including transfers.
Verify a changed lockfile misses, and keep the profile only if it saves time. No build or test is
skipped on a hit. The first cold Next.js build can still print a missing-cache warning.
