# Add a Linux worker

For the owner or machine keeper who lends a Linux machine with Docker to the pool. The controller reaches it over
SSH as a dedicated `cipool` login and starts one-job runner containers there. Linux is the recommended worker.

> **Verified on.** Real services, dry run, for the default mode: the bootstrap ran on real Linux hosts, their host
> keys were pinned, and the connection check passed from a controller on Docker Compose. No runner has been
> started on a worker. The lingering step is checked against code only; its effect on CPU has not been measured.
> Rootless mode (`CIPOOL_ROOTLESS=1`): the bootstrap converted one real Ubuntu 26.04 amd64 host on 2026-12-23. That
> worker then passed readiness and was assigned real jobs, but two heavy jobs at once exhausted its memory
> ([roadmap](../ROADMAP.md#first-amd64-worker-2026-12-23)). Other distributions are covered by simulated tests only.

## Before you start

- A Linux host with Docker installed and running, `sudo`, and an SSH server the controller can reach.
- A running controller with its SSH key ([Compose](controller-docker-compose.md), the
  [published image](../REFERENCE.md#published-controller-image), [Kubernetes](controller-kubernetes.md), or a
  [host service](../REFERENCE.md#run-it-as-a-host-service) with `CIPOOL_SSH_IDENTITY` set).
- On a host that runs other services, plan for rootless mode. It needs the `uidmap` and
  `docker-ce-rootless-extras` packages, `slirp4netns` or `pasta`, systemd, cgroup v2, unprivileged user namespaces,
  and a range of at least 65536 IDs for `cipool` in both `/etc/subuid` and `/etc/subgid`. The full list is in
  [rootless Docker workers](../DOCKER.md#rootless-docker-workers).

## Steps

1. **Get the bootstrap script.** In the dashboard, open **Workers → Add worker**. Under **Prepare the worker**, choose
   Linux. The script holds the controller's public key. When the controller is on a tailnet, the key is limited to
   tailnet addresses; otherwise set **Key usable from** to the controller's address and select **Update script**.
   Then copy the script and save it on the worker as `cipool-worker.sh`. The same script comes from
   `cipool worker bootstrap --os linux --from CIDRS` or `GET /api/v1/worker-bootstrap?os=linux`.

2. **Run it on the worker** as root. Choose one:

   ```sh
   sudo sh cipool-worker.sh                    # host dedicated to CI: cipool joins the docker group
   sudo CIPOOL_ROOTLESS=1 sh cipool-worker.sh  # host that runs other services: rootless Docker for cipool
   ```

   It creates the `cipool` login, installs the controller's key with `restrict`, enables lingering for `cipool`
   (`loginctl enable-linger`, skipped where `loginctl` is missing), and prints the host key fingerprints. The
   `docker` group is root-equivalent on that host, which is why shared hosts should use rootless mode. Running the
   script again rotates the key.

3. **Pin the host key.** Scan once from the controller into a file, compare that file's fingerprint with the one
   the script printed, and append the same file to the controller's `known_hosts` only if they match. Pinning
   the saved scan, not a second scan, means the key you compared is the key you trust:

   | Controller | Scan and compare | Pin |
   |---|---|---|
   | Docker Compose | `docker compose --env-file "$E" exec -T cipool ssh-keyscan -t ed25519 WORKER > worker.scan; ssh-keygen -lf worker.scan` | Append `worker.scan` (the raw `ssh-keyscan` lines, not the fingerprint) to `ssh/known_hosts` in the private directory, then seed again |
   | Published image | `docker exec cipool sh -c 'ssh-keyscan -t ed25519 WORKER > /tmp/worker.scan && ssh-keygen -lf /tmp/worker.scan'` | `docker exec cipool sh -c 'cat /tmp/worker.scan >> /run/cipool/ssh/known_hosts'` |
   | Host service | As the user that runs `cipool serve` (for the systemd unit, use the [Reference's commands](../REFERENCE.md#run-it-as-a-host-service)): `ssh-keyscan -t ed25519 WORKER > ~/worker.scan; ssh-keygen -lf ~/worker.scan` | As the same user: `mkdir -p -m 700 ~/.ssh && cat ~/worker.scan >> ~/.ssh/known_hosts` |
   | Kubernetes | Scan from a machine on the same network path | Update the `known_hosts` key of the `cipool-ssh` Secret, then restart the pod |

   `ssh-keyscan` does not read OpenSSH configuration. For an alias or non-default port, use `ssh -G WORKER_ALIAS`
   in the controller environment to resolve the configured `hostname`, `port` and optional `hostkeyalias`. Scan
   that hostname on that port, then format the first field to match strict host-key lookup: use the hostname when
   there is no `HostKeyAlias`, or the literal alias when set. For a non-default port without `HostKeyAlias`,
   prefix the hostname as `[HOSTNAME]:PORT`. For example, for hostname `worker.example.test`, port `2222` and
   `HostKeyAlias worker-ci`:

   ```sh
   docker exec cipool sh -c 'ssh-keyscan -p 2222 -t ed25519 worker.example.test > /tmp/worker.scan && ssh-keygen -lf /tmp/worker.scan && awk "{\$1=\"worker-ci\"; print}" /tmp/worker.scan > /tmp/worker.alias.scan && ssh-keygen -lf /tmp/worker.alias.scan'
   ```

   Compare the fingerprint with the one printed by bootstrap. If it matches, append `/tmp/worker.alias.scan` to
   `/run/cipool/ssh/known_hosts` (or append its raw lines to the equivalent private file or Kubernetes Secret).
   Without `HostKeyAlias`, retain the scan's original hostname field for port 22, or rewrite it as
   `[worker.example.test]:2222` for this non-default port. For a worker reachable only through a
   proxy, obtain its host key through an independently trusted path.

4. **Register and check.** Enter the worker's SSH address, the login `cipool`, a class (always on, or
   opportunistic and used last) and a slot limit, then select **Register and check**. It checks SSH
   reachability, login and Docker access. **Enable worker** unlocks once all three pass. For a peer that
   discovery found on the tailnet, the CLI does the same, run inside the controller (`cip` on Compose,
   `kubectl -n cipool exec deployment/cipool -c cipool -- cipool` on Kubernetes):

   ```sh
   cipool machine NAME --ssh-user cipool --slots 1
   cipool machine NAME --enable
   ```

5. **Optional: limit the worker** to some accounts or repositories with **Machine settings → Only run**, or
   `cipool machine NAME --allow OWNER,OWNER/REPO`. An empty list allows every enabled repository.

## Verify

- **Register and check** shows SSH reachability, login and Docker access as passing.
- `cipool machines` lists the worker as enabled with its slots. After its next probe, the `docker` column reads
  `rootful`, or `rootless` if you used rootless mode.
- **Workers** shows a recent heartbeat, and `cipool health` shows no failed probes.

For an SSH alias, custom port or proxy, configure OpenSSH where the controller runs. The worker check uses that
configuration with strict host-key checking, just like the runner connection. With Docker Compose, save it as
`ssh/config` in the private directory and seed it. With the published image, add `config` to the persistent SSH
volume mounted at `/run/cipool/ssh`. Both container deployments load it from persistent storage, while
`/home/cipool/.ssh` is a tmpfs for connection sockets. With Kubernetes, add it as the optional `config` key in the
`cipool-ssh` Secret and restart the pod. A host service uses the `cipool` user's normal `~/.ssh/config`.

Use standard OpenSSH host blocks. For example:

```sshconfig
Host worker-ci
    HostName worker.example.test
    Port 2222
    HostKeyAlias worker-ci
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| "Install Docker on this host first." | The script found no `docker` command. Install Docker and run it again. |
| Rootless mode stops and says "Nothing was changed on this host." | A prerequisite is missing; the message names it. Install it, or add the `/etc/subuid` and `/etc/subgid` range, and run again. It also refuses while `cipool=1` containers run on the system daemon: drain the worker first. |
| The check says the SSH login failed, and the worker runs Tailscale SSH | The tailnet policy has no `accept` rule for `cipool` ([Tailscale setup](tailscale.md#workers-that-run-tailscale-ssh)). |
| The check says the SSH login failed on a plain SSH worker | The host key is not in `known_hosts` (the controller uses strict host key checking), or **Key usable from** excludes the controller's address. Pin the key, or regenerate the script with the right range and run it again. |
| "WARNING: loginctl enable-linger cipool failed." | Each controller login will start and stop the user manager. Check `loginctl` on the host. |
| A queued job says "No compatible worker allows this repository" | Every free worker's allow-list excludes the repository. Add it under **Only run** or clear the list. |
| A queued job says "No compatible worker has enough CPU and memory" | With placement on, the worker's free CPU or available memory is below one runner plus the reserve. See [size a Docker worker](../DOCKER.md#size-a-docker-worker-for-placement). |
| On a rootless worker whose firewall blocks private addresses, jobs cannot resolve `github.com` | Containers inherit the host's LAN resolver, which the firewall blocks. Set public resolvers for the worker login ([rootless Docker workers](../DOCKER.md#rootless-docker-workers)). |
| The worker stops answering SSH while several jobs run | It is probably out of memory. Follow [recover a worker that ran out of memory](#recover-a-worker-that-ran-out-of-memory). |
| The `docker` column reads `unknown` | The worker has not been probed since it was enabled. Wait for the next dispatch cycle. |

### Recover a worker that ran out of memory

With `read_only_root` and default memory scratch, a job's workspace files count as memory, so several large jobs can exhaust the host.

1. Disable the worker (`cipool machine NAME --disable`) and cancel its jobs in GitHub. The other workers stay live.
2. If SSH does not recover, restart the host.
3. When the host answers, wait until CIPool tracks no runner on this worker; live mode cleans up finished ones by
   itself. Run `cipool unblock RUNNER` only for a runner that `cipool health` still lists as stuck. Check that
   `docker ps` as `cipool` lists no runner. If the controller also restarted and is in dry run, it cleans up nothing
   and `unblock` refuses. Remove the parked runners [by hand](rollback-and-drain.md#switch-back-to-dry-run), then
   bring live mode back without this worker: it returns by itself with an unchanged approval and passing checks,
   otherwise approve it again. The entries then clear and you can continue. Live mode needs at least one enabled
   listed worker. If this is the only one, cancel or hold its queued pool jobs, enable it in dry run, run readiness and
   approve live mode, then disable it again at once. Its entries still clear while it is disabled.
4. Set fewer slots with `cipool machine NAME --slots 1` ([sizing](../DOCKER.md#size-a-docker-worker-for-placement)).
5. Drain the other workers and wait until no runner is tracked, then
   [switch to dry run](rollback-and-drain.md#switch-back-to-dry-run). Enable every worker you want in
   the pool, run `cipool readiness --configured` and give a new
   [live approval](../REFERENCE.md#live-mode-and-startup). Live mode refuses to resume a disabled worker whose slots
   differ from the approved number.
