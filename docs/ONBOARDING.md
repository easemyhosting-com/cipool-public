# Onboarding: from nothing to a verified dry run

This is the first-time setup path, in order. It was run end to end on real accounts and machines on 2026-12-01.
The detailed reference for each part is linked from its step. Each part also has a task
[guide](guides/index.md) with its own verification note. Everything below stays in **dry run**: cipool reads
from GitHub and checks workers, but it starts no runners and writes no variables until you choose live mode.

Leave [Demo Lab mappings](REFERENCE.md#demo-lab-merge-publisher) disabled during setup. Enabling one
authorizes a real outbound request independently of runner mode.

You need:
- A Docker host for the controller (Linux, or a Mac with colima or Docker Desktop for testing).
- A Tailscale tailnet, if your workers are only reachable over it.
- The GitHub accounts whose private repositories will share the pool.
- At least one Linux worker with Docker.

## 1. Deploy the controller

Follow [Docker Compose deployment](DOCKER.md), or the [Compose guide](guides/controller-docker-compose.md)
([Kubernetes guide](guides/controller-kubernetes.md) for a cluster):

1. Create the private directory outside the repository, owner-only (run `umask 077` first):
   `config/config.toml`, `ssh/id_ed25519` (the controller's
   key, from `ssh-keygen -t ed25519 -N '' -C cipool-controller`), an empty `ssh/known_hosts`, `tokens/` and
   `tailscale/`.
2. Write the env file with `CIPOOL_PRIVATE_DIR`, a node name in `CIPOOL_TS_HOSTNAME`, and a free
   `CIPOOL_DASHBOARD_PORT`.
3. Build the image on the host itself when its CPU architecture differs from your workstation.

To run without containers, install the package and use `deploy/cipool.service`. The host's own Tailscale is then
used.

The controller's database and App credentials live in its volumes. A workstation's ordinary `cipool` commands use
local state. You can either run commands inside the controller with the helper below, or use `cipool remote` from a
workstation with the CLI installed. The remote form runs the controller's existing CLI and does not open local state.
For the Docker deployment, from `deploy/docker` define a helper once per shell:

```sh
E=~/.config/cipool/docker.env
cip() { docker compose --env-file "$E" exec -T cipool cipool "$@"; }
```

For the supplied systemd unit, use an SSH alias with a verified host key and permission to run the CLI as
the service account via noninteractive sudo. From a workstation, run:

```sh
cipool remote --ssh ci-host --systemd -- status
cipool remote --ssh ci-host --systemd -- machines
```

`--systemd` runs the installed CLI as `cipool` with the state and credential directories from
[the shipped unit](../deploy/cipool.service). It does not read unit overrides, so it has no
`CIPOOL_SSH_IDENTITY`: run commands that need the worker key, such as `readiness --configured` and `worker bootstrap`, on the
host with [the Reference's settings](REFERENCE.md#run-it-as-a-host-service). For custom host installs, omit
`--systemd` and configure the SSH login with the controller environment. Verify the expected inventory with
`status` first. For Compose, use the helper above to reach the container's database and credentials.

**On Kubernetes,** items 1-3 above do not apply. Follow the [Kubernetes guide](guides/controller-kubernetes.md)
instead: the SSH key and `known_hosts` go in the `cipool-ssh` Secret, token files in `cipool-tokens`, and the
Tailscale key in `cipool-tailscale-auth`. Define the helper against the pod. The `-i` flag forwards input for
the `cip access apply` confirmation prompt.

```sh
cip() { kubectl -n cipool exec -i deployment/cipool -c cipool -- cipool "$@"; }
```

Install the CLI on a workstation with Python 3.11 or later, in a virtual environment, from this checkout:

```sh
python3 -m venv ~/cipool-venv
. ~/cipool-venv/bin/activate
python3 -m pip install .
```

The `cipool remote` entry point loads only the small remote client before connecting; other `cipool` commands load
the controller runtime. On Windows, use `py -m pip install .` with OpenSSH or kubectl installed. Check the connection
before making changes:

```sh
cipool remote --kube-context CONTEXT -- status
cipool remote --k3s HOST -- status
```

The first command uses your existing kubectl context. The second uses SSH and runs `sudo -n k3s kubectl exec`
on the host. An SSH alias can point to a Tailscale address, a direct address, or a configured jump host.
Both Kubernetes commands find the pod for `deployment/cipool` each time. Use `--namespace`, `--pod` or
`--container` for custom installations. The dashboard lists these commands under **Settings → Workstation connection**.

Where a later section says to seed the private volume or runs `docker compose`, use the Kubernetes step it links to:
[Tailscale sidecar](guides/tailscale.md#kubernetes-sidecar) for section 2, `kubectl port-forward` for section 3, and an
updated `cipool-ssh` Secret plus a pod restart to pin host keys in section 8
([Linux worker](guides/linux-worker.md), step 3).

## 2. Join the tailnet

Guide: [Tailscale setup](guides/tailscale.md).

1. In the Tailscale admin console, create an auth key: **one-time, not ephemeral, pre-approved, short expiry**.
   - **Untagged:** the controller joins as one of your devices. No policy change is needed beyond step 5.
   - **Tagged `tag:cipool`:** add the tag to `tagOwners` first. Rules can then match the controller node alone.
     Existing machines keep their names and tags.
2. Save the key as `tailscale/ts_authkey` in the private directory. Seed the volume and start the stack. The key
   is used once; the node identity is kept in the `ts-state` volume.
3. Check from inside the controller:
   `docker compose --env-file "$E" exec -T cipool sh -c 'tailscale --socket "$CIPOOL_TAILSCALE_SOCKET" status'`.
4. Discovery lists tailnet peers as candidate workers. It skips the controller's own node, and anything that
   isn't Linux or macOS. It reads the local daemon's peer list (`tailscale status`), so the auth key needs no
   Tailscale admin or API permission. `cip status` reports Tailscale as **not installed**, **logged out** or
   **connected**; anything but connected means discovery lists no peers, and you register workers by SSH address.
   For a nonstandard daemon socket, use `TS_SOCKET` or the higher-priority `CIPOOL_TAILSCALE_SOCKET`.
   A peer that was never enabled and that Tailscale no longer lists is removed after `stale_node_days` (default 7).
   To limit workers to devices you have marked, tag them (for example `tag:cipool-worker`) and set
   `tailscale_worker_tags` in `config.toml`. Other devices are then listed read-only as **Not a worker**. Tag a device
   and refresh the inventory to make it configurable ([steps](guides/tailscale.md#tag-machines-as-cipool-workers)).
5. **Workers that run Tailscale SSH** (`tailscale up --ssh`) ignore `authorized_keys` and check the tailnet policy.
   Add an SSH rule with `accept`, not `check`, which would need a browser:
   `{"action": "accept", "src": ["group:cipool-operators"], "dst": ["autogroup:self"], "users": ["cipool"]}`,
   where `group:cipool-operators` lists only the users who run the controller. Do not use `autogroup:member`,
   which lets every tailnet member log in as `cipool`.
   A tagged controller cannot use `autogroup:self`, which only covers user-owned devices. Tag the workers too
   (for example `tag:cipool-worker`, added to `tagOwners`) and add
   `{"action": "accept", "src": ["tag:cipool"], "dst": ["tag:cipool-worker"], "users": ["cipool"]}`.
   Each SSH rule also needs a grant to TCP port 22, and tagged workers with an untagged controller need a rule of
   their own ([details](guides/tailscale.md#workers-that-run-tailscale-ssh)).

## 3. Open the dashboard

The dashboard has no login of its own and listens only on loopback.
- From a workstation, tunnel to the host:
  `ssh -N -L 127.0.0.1:PORT:127.0.0.1:PORT HOST`.
- Open `http://localhost:PORT/`. The local and remote port must be the same number, because the dashboard checks
  the `Host` header.
- If the page shows something else, another process already holds that port. Pick a different
  `CIPOOL_DASHBOARD_PORT`.

To open it from any device on your tailnet without a tunnel, turn on
[remote access](DOCKER.md#remote-access): Tailscale Serve plus Google sign-in limited to the addresses you list.
For Kubernetes, use the [loopback port-forward](KUBERNETES.md) or an authorized authenticated HTTPS proxy.
It needs a Google OAuth client and HTTPS certificates enabled for the tailnet.

## 4. Create the GitHub App

Reference: [GitHub App setup](GITHUB_APP.md). Guide: [GitHub App and billing](guides/github-app-and-billing.md).

1. In the dashboard, open **Get started**. Step 1, Connect GitHub, holds the App form. The GitHub App panel on
   **Integrations** has the same form.
2. Enter the owner account and a globally unique App name (tick **An organization owns the App** for an
   organization). Choose **Single owner (private)** when only the App owner will install it, or **Multiple account
   owners (public)** when other GitHub accounts need to install the shared App. Private is the default. Visibility
   determines which accounts can install; each account owner separately selects the repositories during installation.
   Before continuing, open **View App permissions** to review the exact GitHub permissions,
   levels, purpose, and which person approves each step. Then select **Create on GitHub**.
   You do not need an organization account: the App can belong to a personal account. For a project identity that
   belongs to the team over time, use an organization you control as the App owner. The dashboard shows the recorded
   owner and links to the App's installation page so each account owner can choose repositories.
3. GitHub asks the owner to sign in, including two-factor authentication, and shows the prefilled manifest.
   Confirm **Create GitHub App for OWNER**. GitHub returns to Get started on the same dashboard origin, and the
   controller stores the App's key with owner-only permissions. The step then shows the install link. When the
   dashboard is behind an HTTPS proxy, configure `CIPOOL_DASHBOARD_URL` to the public origin on the controller;
   the Kubernetes and Compose guides show where to set it. If GitHub returns to `localhost`, fix that setting before
   retrying. Keep the callback query out of proxy access logs.
4. In the App's settings on GitHub, tick **Enable Device Flow** and save. The manifest can't set this.

## 5. Install the App on each account

1. For each account, open `https://github.com/apps/APP-NAME/installations/new` **in a browser signed in as that
   account**. GitHub has no API or `gh` command for creating an installation. Use GitHub's account switcher or
   separate browser profiles.
2. Choose **Only select repositories** and pick the private repositories to share.
   - GitHub shows the installation permissions requested. The dashboard's **View App permissions** disclosure
     lists Metadata read, Actions read, Actions variables read/write, repository Administration read/write, and
     organization Administration read. Repository permissions apply only to repositories selected by this account
     owner. Personal billing's `Plan: read` is a separate user authorization, shown at the billing step below.
   - Repository Administration read and write is required. GitHub only lets an App create a repository's
     just-in-time runners with it. The optional collaborator invitation action also uses it.
     Without it, runner creation fails, jobs stay on GitHub-hosted runners, and nothing is pooled. Repository
     access and billing reads still work. `cip app install` prints the same explanation.
3. `cip app status` lists one installation per account with `repository_selection: selected`, and its type.
4. Return to CIPool and select **Refresh inventory** on **Integrations**, or run `cip discover`. Confirm the
   selected private repositories appear in **Repositories**. By default (`auto_enable_private = false`), they stay
   disabled until you review their workflows and explicitly admit them to the pool. Personal repositories can be
   auto-enabled when that option is set; organization repositories are never auto-enabled.

### Installing on an organization

An organization needs no member sign-in. An organization owner opens the same installation link, picks the
organization, chooses **Only select repositories**, and approves the permissions, including Organization
Administration (read). CIPool reads the organization's billing usage with that installation. See the
[scope review](GITHUB_APP.md#organization-administration-read-scope-review).

- If the App was created before that permission existed, add it in the App settings first; the organization owner
  then accepts the change on the installation ([details](GITHUB_APP.md#existing-installations-must-accept-the-new-permission)).
- Discovery records the account as an organization. Its repositories are never enabled automatically, even with
  `auto_enable_private = true`, because other members write their workflows.
- It starts with `organization_allowance_minutes` (2000 by default). Included minutes depend on the organization's
  plan, which CIPool cannot read reliably, so set the real figure: `cip owner ORG --allowance N`.
- Organization repositories still need the organization's Actions policy to allow repository-level self-hosted runners.

## 6. Authorize billing reads per personal account

Skip this step for organizations: they are covered once the installation has the permission.

1. In **Get started**, the completed **Connect GitHub** step means the App is installed; it does not grant personal
   billing access. Open **GitHub App and billing setup**. In the Integrations GitHub App panel, find the account still
   needing usage access and open **View billing permission** beside it. The disclosure explains that this separate
   GitHub user authorization requests `Plan: read` for monthly Actions usage and cannot change a plan or billing
   settings.
2. Select **Allow usage read** for that account. The account owner opens `https://github.com/login/device` while signed
   in as **that** account, enters the displayed code, and approves the request on GitHub.
3. Wait for "Billing authorized", then start the next account. One sign-in runs at a time.

A `gh` CLI token can't replace this step: the billing endpoint needs the `user` scope, which `gh` doesn't request.

## 7. Verify GitHub access

```sh
cip discover           # refreshes accounts and the App's selected repositories
cip auth check         # 200 for repo_access and billing on every account
cip repos              # lists selected private repositories; a fresh default setup leaves them disabled
```

## 8. Add workers

Guides: [Linux worker](guides/linux-worker.md), [macOS worker](guides/macos-worker.md), and, for a computer the controller cannot reach, [outbound worker](OUTBOUND_WORKERS.md) (can be connected, but cannot run jobs yet). For a manually prepared Podman login, see [worker runtime setup](DOCKER.md#choose-a-worker-runtime). For the Docker bootstrap:

1. Open **Workers → Add worker**. Under **Prepare the worker**, choose Linux or macOS.
   - The script holds the controller's public key, restricted by default to tailnet addresses when the
     controller uses Tailscale.
   - If the controller reaches the worker another way, edit **Key usable from** and select **Update script**.
   - Then copy the script and save it on the worker as `cipool-worker.sh`.
2. Run it on the worker with `sudo sh cipool-worker.sh`. It creates the `cipool` login with Docker access, installs the key, and
   prints the host key fingerprints.
   - On Linux it also runs `loginctl enable-linger cipool`, which needs root (the script already requires it), so
     the worker's user manager is not started and stopped on every controller login. Hosts without `loginctl`
     skip this step and say so.
   - On Linux, the `docker` group is root-equivalent. That is acceptable on a host dedicated to CI. On a host that
     runs other services, run the script as `sudo CIPOOL_ROOTLESS=1 sh cipool-worker.sh` instead: `cipool` gets
     its own rootless Docker daemon and no `docker` group. It needs the `uidmap` and `docker-ce-rootless-extras`
     packages, cgroup v2, systemd, and a 65536-ID range for `cipool` in `/etc/subuid` and `/etc/subgid`; the
     script checks all of these first and changes nothing if one is missing. See
     [rootless Docker workers](DOCKER.md#rootless-docker-workers). The `docker` column in `cip machines` reads `unknown` until the worker is enabled and probed; after the
     first probe, check that it reads `rootless`. Rootless mode has been set up on one real
     amd64 host ([evidence](ROADMAP.md#first-amd64-worker-2026-12-23)).
   - On macOS, the script creates a separate colima VM for the `cipool` user. Prefer Linux workers.
3. Pin the host key. Save the scan from inside the controller and print its fingerprint:

   ```sh
   worker_scan=$(mktemp)
   # Host install: run ssh-keyscan -t ed25519 WORKER > "$worker_scan" on the controller host.
   # Compose install:
   docker compose --env-file "$E" exec -T cipool ssh-keyscan -t ed25519 WORKER > "$worker_scan" &&
     ssh-keygen -lf "$worker_scan"
   ```

   These commands use port 22 and the literal hostname. For an OpenSSH alias or a custom port, resolve
   `hostname`, `port` and `hostkeyalias` with `ssh -G ALIAS` in the controller environment, then scan the resolved
   hostname with `ssh-keyscan -p PORT`. If `hostkeyalias` is set, rewrite the scan's first field to the literal
   alias, without the port. For a non-default port with no alias, use `[HOSTNAME]:PORT`. See the detailed
   [Linux worker host-key steps](guides/linux-worker.md#steps) for an example. For Compose, keep the configuration
   in the persistent `ssh/config` file in the private directory; for the published image, add `config` to the
   persistent SSH volume; for Kubernetes, add it to the `cipool-ssh` Secret. Compare the fingerprint with the
   one printed by bootstrap before pinning the saved scan.

   Compare the saved fingerprint with the one printed on the worker. Only if it matches, append that same
   file to `ssh/known_hosts` in the private directory from step 1. For the default Compose setup, use
   `cat "$worker_scan" >> ~/.config/cipool/docker/ssh/known_hosts` and seed again. Remove the temporary file with `rm "$worker_scan"`.
4. Register the worker with login `cipool`, a class and a slot limit, then **Register and check**.
   - Enable it when SSH reachability, login and container runtime access all pass.
   - For a discovered peer, open **Choose a Tailscale peer** in Get started or **Workers → Add worker**.
     Use **Refresh inventory** if needed. The list updates after the controller reports its inventory.
     Choose a peer and select **Configure** to open its Workers row. Under **Worker settings**,
     set the login and slots, then run **Check connection**. Enable the worker separately after every check passes.
     In the CLI, use `cip machine NAME --ssh-user cipool --slots 1` before the connection check.
5. Optionally limit the worker to some accounts or repositories: **Machine settings → Only run**, or
   `cip machine NAME --allow OWNER,OWNER/REPO`. Empty runs every enabled repository. Jobs from other
   repositories wait for another worker.

To use a Kubernetes namespace as a worker instead (one ephemeral pod per job), follow the [Kubernetes namespace guide](guides/kubernetes-namespace-worker.md).

After going live, use **Workers → Drain** to pause launches and **Resume** to rejoin the same approved pool.
[Drain and verify cleanup](guides/rollback-and-drain.md#drain-a-worker) before disconnecting a host.

## 9. Review in dry run

For repeated installs or builds, review the [cache profiles](guides/job-cache.md) before
approving the workflow. Enabling routing alone leaves caching unchanged.

1. Review every workflow in a repository that asks for the pool labels. In **Repositories**, choose **Enable**
   and **Verify workflow**, or run `cip repo OWNER/REPO --enable --verify-workflow`.
2. Preview routing with `cip router`. It's dry run, so nothing is written.
3. Review the queue preview when a trusted, opted-in workflow requests pool labels. Compare each proposed
   placement with the worker's slot limit. Drain the test worker, check that the next preview proposes no
   placements there, then resume it. An empty queue cannot verify placement. Record that check as pending
   if there are no eligible queued jobs.

For a hosted billing and ledger check, keep the test repository disabled. The ledger includes accessible private
repositories while they are disabled. After a hosted job completes and the ledger refreshes, compare the recorded
usage with a fresh GitHub billing read for that repository and UTC month. GitHub billing can lag job completion.
Open **Recommendations** after both runner types have completed the same workflow job. Compare the measured
sample counts and the median and p90 execution times. Queue time comes from the job's own creation timestamp.
Jobs rejected before runner assignment do not count as timing samples.
The router can display an exact billing balance as soon as an enabled account has an enabled, accessible private
repository. Workflow verification is required before routing or dispatch can use that repository.

Dry run starts no runners. Check running-job completion during drain in the owner-approved live canary.
For live Docker and Podman workers, the controller enforces `[runner] max_job_seconds` from GitHub's recorded start time.
If the controller is down or cannot reach a worker at the deadline, it cannot remove the container, so the job can run
past the limit until cleanup succeeds. The worker-side lifetime watchdog (`worker_lifetime_watchdog`) is opt-in and off
by default. If an expired runner cannot be cleaned up because a worker is unreachable, its capacity stays reserved and the
deadline alert explains how to restore access and retry cleanup. This behavior is covered by simulated tests;
real Docker/Podman host behavior remains unverified.
Confirm slot sharing across accounts and repositories before expanding to multi-account live operation.

Live mode has its own gates: a verified runner image, rootless workers on shared hosts, a canary repository and
a rollback drill. [Check the isolated fixture](guides/going-live.md#check-an-isolated-canary-fixture) before requesting approval. See [Going live](guides/going-live.md), [rollback and drain](guides/rollback-and-drain.md) and
the [roadmap](ROADMAP.md). On a shared host, confirm the container runtime operates in rootless mode.
See [worker runtime setup](DOCKER.md#choose-a-worker-runtime) for Podman and Docker context selection.
After dry-run acceptance, configure the [live profile](REFERENCE.md#live-mode-and-startup) with the approved
repositories, workers and egress fixtures. To bring more projects onto a live pool, or switch one between the pool
and hosted runners, follow the [onboarding skill](https://github.com/easemyhosting-com/cipool-public/blob/main/skills/cipool-onboard-repo/SKILL.md). Run `cipool readiness --configured` to see each required check.
The gate verifies rootless Docker through the selected login, including for saved live mode on restart.
Get started summarizes setup progress. Live mode requires all checks and the typed, owner-approved confirmation.
Full readiness pulls the configured digest on the same rootless Docker daemon it inspected.
The pull check passed on a disposable local daemon. Verify it with the selected worker and its registry before a live canary.
The runner image is cipool's own, published by the runner-image
workflow: pin its digest under `[runner]` with `uid = 1001` and `gid = 1001`, and give each worker's `cipool` login a
GHCR pull login unless the package is public ([Runner image](DOCKER.md#runner-image)). Workflows that rely on tools
preinstalled on `ubuntu-latest` need setup steps first. Going live still needs the owner's approval.
Recommended before the canary, on hosts that run other services: turn on `read_only_root` under `[runner]`. Then
create a dedicated Docker network on every worker, with firewall rules that let runners reach only DNS and HTTPS
on public addresses, and set `network` to its name. CIPool does not create either for you. Verify the effective
policy with the [CLI egress probe](REFERENCE.md#worker-egress-probe). Run the canary with
both on, because some jobs break under a read-only root ([Runner hardening](DOCKER.md#runner-hardening)).

## Optional collaborator invitations

Set the top-level `main_account` to the GitHub login that should receive invitations, then open **Repositories**
and select **Choose repositories** under **Collaborator invitations**. You can complete setup and run CIPool
without setting a main account.

1. Choose a role for each repository you want to invite the main account to. The list comes from currently enabled,
   accessible, private, unarchived repositories with a recorded GitHub ID and an enabled owner. Select **Read** or
   **Write** for an organization repository. When the saved owner type is missing or stale, Read may appear for a
   personal repository; the live preview checks the owner type and refuses that role. GitHub only supports **Write**
   for invitations to personal repositories.
2. Select **Preview invitations** and review the recipient and each repository-role pair. CIPool checks current
   access and pending invitations in GitHub. If the recipient already has access or a pending invitation, review
   that repository in GitHub before trying again.
3. Choose **Cancel** to discard the preview, or **Send invitations** to approve the displayed batch. CIPool rechecks
   the entire batch before sending any invitation. The dashboard preview is single-use and expires after five
   minutes. If scope has changed, start a fresh selection. If the recipient is a member of a repository's
   organization or an Enterprise Managed User in the same enterprise, GitHub grants access immediately instead of sending an invitation. CIPool reports the approved access as granted and does not claim this request created it.
4. Review each result:
   - **Invited, awaiting acceptance**: GitHub created an invitation. Sign in to GitHub as the recipient and check
     the repository and role before accepting.
   - **Access granted**: GitHub gave access directly, and CIPool confirmed the recipient now has the approved role.
     There is nothing to accept.
   - **Unconfirmed**: CIPool could not confirm what GitHub did, for example after a lost response, a server error,
     an invitation that did not match the approved repository, recipient and role, or access it could not verify
     after a 204. Check pending invitations and access in GitHub before retrying. CIPool sends nothing more from the
     batch and marks the rest as skipped.
   - **Failed**: CIPool could not send the request, or GitHub refused it. Nothing was written. Use the result detail
     to identify the cause. The batch continues with the next repository.
   - **Skipped**: an earlier result, timeout, stop or failed scope check prevented this repository from being sent.
     Nothing was granted for it.

Confirming this action writes to GitHub even when routing is in dry run. Preview checks have a 75-second budget.
Apply has 75 to 115 seconds, depending on batch size, with up to five repositories. Time spent at the CLI's
`INVITE` prompt is outside both budgets. Each send requires at least 40 seconds in the apply budget. The reserve
covers 5 seconds for transmission, 30 for the response, and 5 to verify a direct grant.
If scope times out before the first send, the dashboard returns HTTP 409 with no invitation sent. If a later check
times out after earlier results, the dashboard reports those results and marks unsent repositories as skipped.
If a sent request times out before GitHub confirms it, that repository is unconfirmed. The dashboard keeps the
recipient and affected repositories in this browser tab's session storage until you acknowledge the result, including
after a reload in the same tab. It does not store the preview token. Check GitHub before starting another batch.

A stopping controller refuses new dashboard previews and applies. The stop grace period (`stop_grace_s`) bounds how
long it waits for an admitted send and for active dashboard applies to report. If shutdown interrupts an apply
before its results reach the dashboard, check GitHub for pending invitations and verify the recipient's repository
access before retrying. CLI applies do not receive the controller's drain state or send gate, so stop or wait for
separate CLI batches before stopping the controller. See [the command reference](REFERENCE.md#collaborator-invitations).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Worker check says the SSH login failed, and the worker runs Tailscale SSH | The tailnet policy has no `ssh` rule for the `cipool` login. Add the rule from step 2. |
| Compose network fails to start with "Pool overlaps" | The default bridge range is taken. Set `CIPOOL_BRIDGE_SUBNET` to a free range. |
| Container files from your home folder appear empty on a Mac | colima and Docker Desktop VMs only see some host paths. Seed the private volume instead of bind-mounting (the guide's default). |
| Billing endpoint returns 404 with a `gh` token | That token lacks the `user` scope. Use the App's billing sign-in (step 6). |
| "Finish the current GitHub sign-in before starting another" | Billing sign-ins run one at a time. Complete or let the current code expire first. |
| Image build fails with `apt-get` exit 100 | The Debian mirror timed out. Retry the build. |
| `cip auth status` says "token file refused" | Other users can read the file in `tokens/`. Make it owner-only (`chmod 600`) and seed again. The account has no credential until then. |
| A queued job says "No compatible worker allows this repository" | Every worker with free slots has an allow-list that excludes the repository. Add it under **Only run** or clear the list. |

### Resuming a billing sign-in

If you navigate away while billing approval is pending, reopen Accounts or the GitHub integration panel. The active display code returns from the controller while it is valid. Finish the existing GitHub approval before starting another. The code disappears after completion, failure or expiry. This recovery covers browser navigation and reload while the same controller process is running; it does not persist a pending Device Flow across controller restarts.
