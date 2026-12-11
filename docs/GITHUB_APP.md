# GitHub App setup

For self-hosting, create and own a GitHub App from your CIPool controller. It is private by default, so only its owner
account can install it. To install the same App on other GitHub accounts you manage, create it as public. Keep its
private key in your protected controller configuration; never share it with unrelated operators.

## Why an App, and what it can and cannot do

| Need | Token used | Notes |
|---|---|---|
| Write `CI_RUNNER`, list runs, jobs and runners, register runners, invite collaborators | **Installation token** | Made from the App's private key, lasts about 1 hour, refreshed automatically. Limited to the repos each account chose at install time. |
| Read a personal account's monthly billing usage | **User access token** (device sign-in) | Billing needs the "Plan" *user* permission, which an installation token cannot carry. One sign-in per account; the token expires and is refreshed automatically. |
| Read an organization's monthly billing usage | **Installation token** | Needs Organization "Administration: read". Nobody signs in: an organization owner approves the permission once when installing. |
| Accept a collaborator invitation | The recipient’s GitHub session | Review and accept the invitation in GitHub. |

An OAuth App was considered and rejected: its tokens use broad classic scopes (full access to every private repo),
cannot be limited per repo, and give no short-lived tokens.

## What the App owner controls

- The App is **owned by** the GitHub account you choose: permissions and settings are edited there. For a
  self-hosted installation, this is the operator's own account or organization.
- The owner can be a personal account or organization. No organization account is required. For a durable project
  identity, prefer an organization the project team controls.
- The App is **installed by** each account owner, who chooses which repos it can see.
  A collaborator cannot install an App on someone else's personal account, so each account needs one visit.
  An organization owner installs it on the organization the same way.
- Choose the App's visibility when you create it. **Private** (the default) means only the owning account can install
  it, which fits a single-owner setup. **Public** lets other account owners install the shared App. Visibility only
  controls who can install; each account owner still chooses which repositories to share. Without the private key
  nobody can act as the App, so installing a public App never discloses its private key. Installing does grant the
  controller that holds the key access to the repositories the installer selects, through installation tokens, so
  install only an App whose operator you trust.
- For a self-hosted CIPool controller, create an App owned by the operator (personal account or organization) and keep
  its private key on that controller in the protected App directory. Do not distribute `app.pem`, `client_secret`, or
  other App credentials to users of a shared maintainer-owned App. A public App can be installed by many accounts, but
  possession of its private key lets a controller mint installation tokens for installations of that App; sharing the
  key across unrelated self-hosted operators would cross the intended trust boundary. A future centrally operated
  service may hold one product App key server-side only after tenant authorization and isolation are designed and
  reviewed. See the [product direction and SaaS gate](ROADMAP.md#product-direction-decision-recorded-2026-12-04).
- The dashboard shows the App owner when GitHub metadata is available and links directly to the public installation
  page. Each installer still chooses which repositories the App can access.
- Set `main_account` only if you want to send [optional collaborator invitations](ONBOARDING.md#optional-collaborator-invitations).

## Steps

Before creating the App, select **View App permissions** in the dashboard to review the exact names, access levels,
purposes and approval steps. Each account owner sees the same disclosure before installing the App and choosing
which repositories to share. Before personal billing sign-in, **View billing permission** explains the separate
`Plan: read` user authorization and its read-only purpose.

In the dashboard, open **Get started** (step 1, Connect GitHub) or the GitHub App panel on **Integrations**. Enter
the App owner and name, then approve creation in GitHub as that owner; GitHub returns to Get started. After enabling Device Flow in the App settings, use the dashboard installation link and
authorize billing for each account (**Allow usage read** on Accounts or the GitHub App panel). The commands below are available for terminal-based setup.

When the dashboard is behind an HTTPS reverse proxy, set `CIPOOL_DASHBOARD_URL` on the controller to the public
origin, for example `https://cipool.example.com` (no path or trailing slash). The GitHub App manifest callback is
built from that value. Keep the callback behind the dashboard's authentication and configure every proxy layer not
to log its query string: GitHub sends a short-lived, one-use code there. Do not derive this callback from an internal
service name or a loopback `Host` header. If GitHub returns the browser to `localhost` or `127.0.0.1`, correct the
controller's public URL and restart it before starting App creation again. If the first App was created in GitHub but
the callback did not reach CIPool, its credentials were not saved; remove that incomplete App or use a new name and
repeat creation after fixing the origin. This setting is for dashboard creation behind a proxy; the terminal
`cipool app create` command runs its own short-lived loopback callback server.

1. **Create it.** On a machine with a browser (or forward port 8788 from your service host: `ssh -L 8788:127.0.0.1:8788 ci-host`):

       cipool app create                 # single owner (private, the default); add --org NAME to own it under an organisation
       cipool app create --visibility public   # several accounts: other account owners can install it

   Sign in to GitHub as the owner account, click *Continue to GitHub*, then *Create GitHub App*.
   cipool stores the credentials in `~/.config/cipool/app/` with owner-only permissions.
   Prefer to click through by hand? `deploy/github-app-manifest.json` has the exact permissions. The dashboard's
   **View App permissions** disclosure shows these names, levels and purposes before continuing.

2. **Enable device sign-in.** Open the App's settings page (the success screen links to it) and tick *Enable Device Flow*.
   GitHub's manifest cannot set this one box. Also confirm *Expire user authorization tokens* is on (the default).

3. **Install it on each account**, signed in as that account. GitHub only allows this in the browser; there is no
   API or `gh` command for creating an installation. Use a separate browser profile or GitHub's account switcher
   for each account:

       cipool app install                # prints the install link

   Accounts other than the owner can only install a public App (see step 1).

   Choose *Only select repositories* or *All repositories*. Private repos only are used by cipool either way. The
   account owner reviews the installation permission request; the dashboard repeats the permission and repository
   scope at the install step.

   Return to CIPool and select **Refresh inventory** on **Integrations**, or run `cipool discover`. Confirm the
   selected private repositories appear in **Repositories**. By default (`auto_enable_private = false`), discovery
   leaves them disabled until you review workflows and enable them. Personal repositories can be auto-enabled when
   that option is set; organization repositories are never auto-enabled.

4. **Billing sign-in per account**:

       cipool auth login alice           # shows a code; approve at github.com while signed in as alice

   If you approve while signed in as a different account, cipool refuses the token and tells you who approved.
   **View billing permission** identifies the separate GitHub user permission as `Plan: read`, used for monthly
   personal-account Actions billing usage, and states that it cannot change billing or plans.
   The dashboard runs one billing sign-in at a time: finish one code before starting the next. A `gh` CLI token
   cannot stand in for this step, because it lacks the `user` scope the billing endpoint requires.

5. **Check everything** (status codes only, no token is printed):

       cipool auth check
       cipool app status

## Permissions requested

| Permission | Level | Used for |
|---|---|---|
| Metadata | Read | Required by GitHub |
| Actions | Read | Runs, jobs, runner list |
| Variables (repository) | Read and write | The `CI_RUNNER` variable |
| Administration (repository) | Read and write | Register ephemeral runners (GitHub requires it for repository-level JIT runners), invite collaborators |
| Plan (account) | Read | Billing usage of personal accounts |
| Administration (organization) | Read | Billing usage of organizations (`GET /organizations/{org}/settings/billing/usage`) |

No webhook (inactive), no code access, no pull request or workflow access.

### Organization Administration (read): scope review

CIPool needs this permission only for the organization billing usage endpoint. It is requested **read only**:
write access at organization level would let the App change organization settings. Read access is still broader
than billing. It lets the installation token read other organization settings, for example member and team
settings, runner groups and Actions policies. CIPool calls only the billing usage endpoint with it. Personal
accounts are unaffected: the permission applies only to installations on organizations.

### Existing installations must accept the new permission

Apps created before this permission was added do not have it. The App owner adds *Organization permissions →
Administration: Read-only* in the App's settings, or recreates the App from the updated manifest. GitHub then asks
each organization owner to review and accept the change on the installation's settings page. Until an organization
accepts, its billing reads return 403. CIPool then shows a note on that account ("organization must accept the
App's Organization Administration (read) permission") and holds routing writes for it, as for any unreadable usage.
Personal accounts need to do nothing.

Verified on 2026-12-01 with three personal accounts in dry run: creation from the dashboard, Device Flow, selected-
repository installations and billing sign-ins all worked, and `cipool auth check` returned 200 everywhere.

## If something does not line up

- **GitHub rejects `plan` in the manifest**: create the App, then add *Account permissions → Plan: Read* in its settings.
  Accounts re-approve the new permission on their next sign-in.
- **Billing returns 403 or 404 after sign-in**: run `cipool auth check`. The billing endpoint only works for accounts on
  GitHub's enhanced billing platform. If an account is not, use a fine-grained token (`Plan: read`) in
  `~/.config/cipool/tokens/OWNER` for that account. A token file always overrides the App.
- **Organization billing returns 403 or 404**: an organization owner has not accepted Organization Administration
  (read) yet, or the organization is not on GitHub's enhanced billing platform. `cipool status` prints the note.
- **Installation token fails**: `cipool app status` lists installations and their type (user or organization); a
  suspended or missing one shows there.

## Rotation and revocation

- Installation tokens and user tokens rotate on their own.
- Rotate the App's private key in its settings, then replace `~/.config/cipool/app/app.pem`.
- To remove the App's repository access, uninstall the App from that account in GitHub's installed Apps settings.
- To revoke the user's billing authorization, revoke CIPool's App under **Authorized GitHub Apps** in that user's
  GitHub settings. Then remove CIPool's local copy at `~/.config/cipool/app/users/OWNER.json` from the active
  App directory. Deleting the file only clears the local credential. If CIPool uses another billing credential
  for this account, remove that credential separately.
- Delete the App in its settings to cut off everything at once.

For the supplied systemd unit, set up the App and billing sign-ins as the service user with
`CIPOOL_APP_DIR=/var/lib/cipool/app`. The service needs write access there to refresh user credentials.
