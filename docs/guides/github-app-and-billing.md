# GitHub App and billing

For an operator connecting GitHub accounts they manage, and for each account owner who approves CIPool on their
account. A self-hosting operator creates and owns their GitHub App, then installs it on participating accounts.
Personal accounts then authorize a read-only billing sign-in; organizations need no sign-in. The reference, including
every permission, is [GitHub App setup](../GITHUB_APP.md).

> **Verified on.** Real services, dry run: the shared-App path worked on three personal accounts, including selected
> private repositories and separate billing authorization. An earlier disposable loopback run recorded a fresh
> operator-owned App creation, GitHub callback, manifest exchange and protected credential save. On 2026-12-04, a
> follow-up read the saved owner and install link and verified the existing personal-account installation, selected
> private-repository access and separate billing authorization. After refresh, inventory showed one accessible private
> repository disabled; no before/after count was captured. No worker, routing write or pooled job was used. A fresh
> creation through the public HTTPS reverse-proxy callback has not been checked against GitHub. Organizations are
> covered by simulated tests only.

## Before you start

- A running controller in dry run, and its dashboard open.
- A globally unique name for the App, and the account that will own it.
- For each participating account, a browser session signed in as that account (GitHub's account switcher or a
  separate browser profile). GitHub has no API or `gh` command for installing an App.
- For an organization: an organization owner, and an Actions policy that allows repository-level self-hosted
  runners.

## Create the App

1. On **Get started** (step 1, Connect GitHub) or the GitHub App panel on **Integrations**, enter the owner account
   and the App name. Tick **An organization owns the App** if it does. Visibility defaults to single owner (private);
   select **Multiple account owners (public)** if other GitHub accounts will install it, because a private App can
   only be installed by its owner. Before continuing, select **View App
   permissions** and review the names, levels, purpose and approval owner for each requested permission. Select
   **Create on GitHub** when ready.
2. GitHub asks the owner to sign in, including two-factor authentication, and shows the prefilled manifest.
   Confirm **Create GitHub App for OWNER**. GitHub returns to Get started, and the controller stores the App's key
   with owner-only permissions.
3. In the App's settings on GitHub, tick **Enable Device Flow** and save. The manifest cannot set it. Keep
   **Expire user authorization tokens** on.

When this dashboard is behind an HTTPS reverse proxy, configure `CIPOOL_DASHBOARD_URL` to the public origin before
creating the App. GitHub must return to that same origin. Keep the callback behind authentication and ensure proxy
request logs omit query strings.

From a terminal instead: `cipool app create` (add `--visibility public` when other account owners will install it,
`--org NAME` for an organization-owned App, and `--no-browser` on a headless host with port 8788 forwarded).

## Install it on each account

Open the install link (shown on Get started, or printed by `cipool app install`) while signed in as the account.
Choose **Only select repositories** and pick the private repositories to share. Repository Administration read
and write is required: GitHub only lets an App create a repository's just-in-time runners with it. Without it,
jobs stay on hosted runners and nothing is pooled.

The account owner reviews the installation permission request on GitHub and selects the repositories CIPool can
access. The dashboard's **View App permissions** disclosure lists Metadata (read), Actions (read), Actions
variables (read/write), repository Administration (read/write), and organization Administration (read). Personal
billing's `Plan: read` is a separate user authorization shown at the billing step below.

Return to CIPool and select **Refresh inventory** on **Integrations**, or run `cipool discover`. Confirm the selected
private repositories appear in **Repositories**. By default (`auto_enable_private = false`), discovery leaves them
disabled until you review workflows and enable them. Personal repositories can be auto-enabled when that option is
set; organization repositories are never auto-enabled.

## Authorize billing: personal accounts

1. On **Accounts**, or the Integrations GitHub App panel, open **View billing permission** before selecting
   **Allow usage read** for one account. It explains this separate GitHub user authorization requests `Plan: read`
   for monthly Actions billing usage and cannot change a plan or billing settings. The action shows a code. From a
   terminal: `cipool auth login alice`.
2. Open `https://github.com/login/device` signed in as **that** account and enter the code. It asks for
   `Plan: read` only. If a different account approves, CIPool refuses the token and says who approved.
3. Wait for "Billing authorized", then start the next account. One sign-in runs at a time.

An account owner who will not sign in can use estimate mode instead: **Estimate from job history instead** in the
GitHub panel. Routing then uses the job history plus a safety margin ([usage fallback journey](../USER_JOURNEYS.md#20-an-account-owner-wont-do-the-usage-sign-in-owner-account-owner)).

## Authorize billing: organizations

An organization owner installs the App on the organization the same way and approves Organization Administration
(read). Nobody signs in: CIPool reads the organization's billing with the installation token. Then:

- Set the organization's real allowance. It starts at `organization_allowance_minutes` (2000 by default) because
  CIPool cannot read the plan: `cipool owner example-org --allowance 3000`.
- Enable each repository by hand after review. Organization repositories are never enabled automatically.
- If the App was created before it requested Organization Administration (read), add the permission in the App
  settings, and the organization owner accepts it on the installation
  ([details](../GITHUB_APP.md#existing-installations-must-accept-the-new-permission)).

## Verify

Run these inside the controller, where its state lives: `cip` on Docker Compose
([helper](controller-docker-compose.md)), `docker exec cipool cipool` for the published image, or
`kubectl -n cipool exec deployment/cipool -c cipool -- cipool` on Kubernetes. On a host install, run `cipool`
directly.

```sh
cipool discover
cipool auth check     # 200 for repo_access and billing on every account
cipool app status     # one installation per account, repository_selection: selected, and its type
cipool repos          # selected private repositories; a fresh default setup leaves them disabled
```

**Accounts** shows each account's type, usage source and remaining minutes.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Billing returns 404 with a `gh` token | The `gh` token lacks the `user` scope. Use the App's billing sign-in. |
| "Finish the current GitHub sign-in before starting another" | Billing sign-ins run one at a time. Complete the current code or let it expire. |
| Billing returns 403 or 404 after sign-in | The account may not be on GitHub's enhanced billing platform. Put a fine-grained token with `Plan: read` in `~/.config/cipool/tokens/OWNER`; a token file overrides the App. |
| Organization billing returns 403 | The organization has not accepted Organization Administration (read). `cipool status` shows the note, and routing writes for it hold. |
| GitHub rejects `plan` in the manifest | Create the App, then add **Account permissions → Plan: Read** in its settings. Accounts re-approve on their next sign-in. |
| `cipool auth status` says "token file refused" | Other users can read the token file. `chmod 600` it. The account has no credential until then. |
| An installation is missing | `cipool app status` lists installations and their type; a suspended or missing one shows there. Install again as that account. |
| GitHub returns to `localhost` or the callback cannot connect | For a dashboard behind HTTPS, set `CIPOOL_DASHBOARD_URL` to the public origin in the controller deployment, restart it, and start App creation again. Keep the callback behind the same authentication and exclude callback query strings from proxy logs. If GitHub created an App during the failed attempt but CIPool did not save its credentials, remove that incomplete App or choose a new name. |
