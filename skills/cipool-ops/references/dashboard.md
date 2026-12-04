# Dashboard operations

Use the running version's [dashboard journeys](../../../docs/USER_JOURNEYS.md#dashboard-journeys), [onboarding guide](../../../docs/ONBOARDING.md), and [GitHub App setup](../../../docs/GITHUB_APP.md) when exact labels or steps differ.

| Screen | Operator actions and verification |
|---|---|
| Get started | Follow the setup checklist. Inspect its acceptance checks and verify the mode badge. |
| Integrations | Inspect connector state, create the GitHub App, find installation and billing actions, or refresh inventory. Check each account's access after refresh. |
| Workers | Inspect the detected container runtime, backend, heartbeat, used slots and runner state. Prepare the worker separately. Register and check saves a disabled worker and probes it. Enable after a successful check and explicit admission. Drain pauses new placement, then verify the next plan skips the worker. Resume restores eligibility. |
| Repositories | Review GitHub access and workflow attestation before enablement. Edit priority and caps as requested. Reread each affected row. |
| Accounts | Inspect billing source and remaining usage. Authorize billing per personal account, or edit allowance, reserve and hysteresis. Keep unknown usage distinct from zero. |
| Queue | Inspect placement and wait reasons. Prioritize an eligible job or undo priority. Verify its updated queue state. |
| Activity | Inspect alerts, timings and decisions. Preview routing reads usage and can record local results without writing GitHub variables. Wait for it to finish before starting another. Verify alert resolution in the resolved list. |
| Overview and Recommendations | Read fleet state, minutes and suggested candidates. Recommendations are advisory. |
| Settings | Read mode, health settings, labels and placement. Use the CLI for health-setting writes. Follow the approved canary or rollback procedure for mode changes. |

## Redirect and callback troubleshooting

When a GitHub App creation flow returns to `localhost`, first compare the browser's dashboard origin with the
controller's configured `CIPOOL_DASHBOARD_URL`. For a public HTTPS dashboard, that value must be the public origin
with no path or trailing slash. The controller uses it to construct `/github/app/callback`, even when a trusted
reverse proxy intentionally rewrites `Host` and `Origin` to loopback for its local request checks.

Trace the request through each proxy. Preserve the configured public origin for callback generation, keep the callback
behind the same authentication as the dashboard, and omit query strings from access/request logs because the callback
carries a one-use GitHub code. Do not expose codes, states, cookies or authorization headers in logs or chat. Do not
start another App creation attempt until the public origin and proxy settings are fixed. If GitHub created the App but
the callback did not reach CIPool, check `cipool app status` without opening credential files; the private key may
not have been exchanged or saved, so remove the incomplete App or retry with a new name after fixing the URL.

Use the current deployment's documented environment/config mechanism. Do not infer a public URL from an untrusted
forwarded header or modify the proxy's origin checks to accept arbitrary hosts. A local loopback tunnel should leave
`CIPOOL_DASHBOARD_URL` unset.

## Fresh GitHub App acceptance

1. Select the refreshed build on a separate loopback-only dry-run controller with fresh SQLite, empty config, empty token and App directories, no existing GitHub CLI login, and no access to the owner's Tailscale daemon. Use the checklist below to start the fixture locally if needed. A controller that already has an App refuses a second one.
2. Confirm the browser is signed in as the supplied owner. In **Get started → Connect GitHub**, fill **App owner** and a unique **App name**, then select **Create on GitHub**. Confirm the matching owner on GitHub. Keep the dashboard origin stable so GitHub returns to the same local controller.
3. Verify the callback returned to **Get started** and exposed an install link. Confirm `auth.configured: true` and `live: false` in `GET /api/v1/state`. Check the App credential files have mode 0600 without opening them.
4. Open the App's GitHub settings. Check **Enable Device Flow**, save, and reload to confirm it persisted. GitHub's manifest does not set it.
5. When installation is in scope, pick **Only select repositories** and the owner-selected private test repository. App installation shares repository access with the App. Enabling that repository for CIPool dispatch is a separate decision.
6. After installation, check **Get started** again. **Connect GitHub** can be complete while personal usage access is still missing: App installation does not authorize billing. In the active **Allow reading usage** step, choose **Open GitHub App and billing setup**. In the Integrations panel, use the account row still marked as needing usage access; inspect **View billing permission** before starting **Allow usage read**. The account owner must approve the separate GitHub user permission `Plan: read` through Device Flow. It reads monthly Actions usage and cannot change billing or plans. Start one Device Flow at a time, and verify repository and billing status with `cipool auth check` after approval. Organization billing uses installation permissions instead.

### Explain permissions before asking for approval

- Before App creation or installation, direct the human to **View App permissions**. It lists Metadata (read), Actions (read), Actions variables (read/write), repository Administration (read/write), and organization Administration (read), plus each purpose and approval step. Explain that installation owners select repository scope. Organization Administration read grants broader organization-settings read access, though CIPool uses it only for billing usage. Personal `Plan: read` approval is separate and appears with billing authorization.
- Before personal billing Device Flow, direct the account owner to **View billing permission** beside **Allow usage read**. This is the separate GitHub user permission `Plan: read` for monthly Actions usage, not a change to the App installation. It cannot change billing or plans. Organization billing is covered by the organization's installation approval and does not use Device Flow.
- If a user says "I installed the GitHub App, what next?", distinguish the completed App installation from personal billing authorization and name the exact next UI path: **Get started → Open GitHub App and billing setup → account row → View billing permission → Allow usage read**. Do not start the Device Flow on the user's behalf; the account owner must approve it on GitHub. The dashboard must make this distinction explicit in the active setup step.
- A repository-scoped fine-grained PAT for a manual acceptance workflow is a distinct credential and permission set. State its target repository and Contents/Actions access before requesting it; do not describe those token permissions as GitHub App permissions.

### Explain GitHub App status and ownership

- The Integrations App badge **Configured** means the controller has saved App credentials. It does not say that the
  current dashboard viewer installed the App. Use the named account rows to explain where repository access is
  available and whether the controller recently verified an App token.
- Do not describe repository access through a PAT or `gh` login as an App installation. The panel distinguishes App
  access from repository access available through another credential.
- GitHub Apps belong to the personal account or organization that created them. No organization account is required.
  For a long-lived project identity, recommend the organization the project team controls. CIPool-created Apps are
  public and can be installed from their App page by other accounts, which still choose their repository scope.
- The controller saves owner login and owner type when it creates an App. For older configs, the next installation
  inventory read asks GitHub's App endpoint for the owner and stores that metadata without making discovery fail if
  the optional lookup is unavailable. Keep actual owner logins out of repository fixtures and general docs.

### Start a local App acceptance fixture

Run from an approved checkout with the refreshed export already copied into `cipool/web_dist`. Use an unused port and activate a Python environment with CIPool's dependencies installed. The clean environment and unavailable Tailscale CLI keep this fixture separate from existing accounts and worker inventory.

```sh
umask 077
cipool_python=$(command -v python3)
mkdir -p "$HOME/.cache"
fixture_dir=$(mktemp -d "$HOME/.cache/cipool-app-acceptance.XXXXXX")
mkdir "$fixture_dir/data" "$fixture_dir/app" "$fixture_dir/tokens" "$fixture_dir/gh"
: > "$fixture_dir/config.toml"
env -i HOME="$HOME" PATH=/usr/bin:/bin \
  GH_CONFIG_DIR="$fixture_dir/gh" CIPOOL_HOME="$fixture_dir/data" \
  CIPOOL_APP_DIR="$fixture_dir/app" CIPOOL_TOKEN_DIR="$fixture_dir/tokens" \
  CIPOOL_TAILSCALE=/usr/bin/false CIPOOL_TAILSCALE_SELF_WORKER=0 \
  PYTHONDONTWRITEBYTECODE=1 "$cipool_python" -m cipool.cli \
  --config "$fixture_dir/config.toml" --db "$fixture_dir/data/acceptance.db" \
  serve --bind 127.0.0.1 --port 19630
```

Open `http://127.0.0.1:19630/get-started/` in the browser running on the controller host. Keep the same fixture if the next task uses the App. Record where its private state lives outside Git.
