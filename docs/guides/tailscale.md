# Tailscale setup

For the owner whose workers are reachable only over a Tailscale tailnet. With Tailscale, the controller lists
tailnet peers as candidate workers and reaches them over SSH on their tailnet addresses. Without it, register
workers by SSH address instead.

> **Verified on.** Real services, dry run, for the Docker Compose sidecar: the controller joined a real tailnet and
> reached a real Linux worker over it. Detection of "not installed", "logged out" and "connected" is covered by
> simulated tests only. The Kubernetes sidecar component has only been rendered and tested offline; it has never
> run on a cluster. The SSH rule for workers that run Tailscale SSH is part of [Onboarding](../ONBOARDING.md#2-join-the-tailnet),
> which was run end to end in dry run.

## Before you start

- A tailnet, and admin access to its Tailscale admin console (to create keys and edit the policy file).
- Workers already on the tailnet, running Linux or macOS. Discovery skips other systems and the controller's own
  node.
- A controller on Docker Compose or Kubernetes, or a host install where the host itself runs Tailscale.
- A tailnet policy that lets the controller's node reach each worker on TCP port 22. For workers that run
  Tailscale SSH, Tailscale requires this network access in addition to the SSH rule; it applies to every
  controller type.

## Create the auth key

In the admin console, under **Settings → Keys**, create a key that is **not reusable**, **not ephemeral** and
**pre-approved** (if device approval is on), with a short expiry such as one day. The key is used once; after
that the node identity lives in the sidecar's state. Choose one:

- **Untagged.** The controller joins as one of your devices. No policy change is needed beyond the SSH rule below.
- **Tagged `tag:cipool`.** Add the tag under `tagOwners` first, then create the key with it. Rules can then match
  the controller node alone. Existing machines keep their names and tags.

The auth key needs no admin or API permission: discovery reads the local daemon's peer list.

## Docker Compose sidecar

1. Save the key as `tailscale/ts_authkey` in the private directory, seed again and start the stack
   ([Controller on Docker Compose](controller-docker-compose.md)). The sidecar sees only its own `tailscale/`
   subdirectory, never the SSH key.
2. Check the node from inside the controller:

   ```sh
   docker compose --env-file "$E" exec -T cipool sh -c 'tailscale --socket "$CIPOOL_TAILSCALE_SOCKET" status'
   ```

## Kubernetes sidecar

Add the component `deploy/kubernetes/components/tailscale` to your overlay, or apply
`deploy/kubernetes-tailscale`. It needs Kubernetes 1.29 or later and a namespace that does not enforce Pod
Security `baseline` or `restricted`, because the sidecar needs `NET_ADMIN`, `NET_RAW` and `/dev/net/tun`.

Create the `cipool` namespace first if it does not exist yet (`kubectl create namespace cipool`).

```sh
kubectl -n cipool create secret generic cipool-tailscale-auth --from-file=ts_authkey=PATH_TO_KEY_FILE
kubectl apply -k deploy/kubernetes-tailscale
kubectl -n cipool exec deployment/cipool -c cipool -- tailscale --socket /var/run/tailscale/tailscaled.sock status
```

Delete the `cipool-tailscale-auth` Secret once the node has logged in. Deleting `cipool-tailscale-state` logs the
node out. What the component adds and why it uses kernel mode is in
[Tailscale sidecar](../KUBERNETES.md#tailscale-sidecar).

## Host install

The host's own `tailscaled` is used. Set `CIPOOL_TAILSCALE` if the `tailscale` CLI is not on `PATH`; on macOS the
app's bundled CLI is found automatically. Open **Workers** and select **Connect Tailscale** to start host sign-in,
or run `cipool tailscale connect`. The controller's service account needs permission to use the daemon.
After approving the device, use **Refresh inventory** or `cipool discover`.

In Docker Compose or Kubernetes, the Workers page explains how to enroll the sidecar with a one-time deployment
key. The dashboard does not accept that key.

## Kubernetes workers over Tailscale

Join the VM that serves the Kubernetes API to the tailnet when the controller reaches the API through that VM.
Use the VM's tailnet address in the scoped kubeconfig and verify the server certificate. The controller needs
TCP 6443 to the tagged API host. Bootstrap SSH, if needed, also requires TCP 22. The controller still needs
Kubernetes RBAC scoped to the runner namespace.

Tag dedicated controller and worker VMs at enrollment, including ephemeral VMs that run a worker. Use a separate
worker tag, such as `tag:cipool-worker`, and keep the controller's `tag:cipool` identity scoped to controller
operations. For an existing shared VM, inspect the active policy and prepare the replacement grants before
changing its tags. Tagging can change who can administer the VM and which other services can reach it.

Job pods connect to GitHub over HTTPS using the cluster network and its DNS. They need no Tailscale sidecar,
auth key, or tailnet tag. Keep the runner namespace restricted and use [the worker egress policy](kubernetes-namespace-worker.md)
when public HTTPS and DNS are sufficient for the workflows.

## Workers that run Tailscale SSH

A worker started with `tailscale up --ssh` answers port 22 on its tailnet address and checks the tailnet policy
instead of `authorized_keys`. Add an SSH rule that lets the controller log in as `cipool`. Use `accept`: `check`
asks for a browser sign-in that the controller cannot complete.

Limit the source to the users who run the controller. Define a group for them under `groups`, here
`group:cipool-operators`, and list only those users in it. Do not use `autogroup:member`: it lets every tailnet
member log in as `cipool`, and on a rootful Linux worker (the default) the `cipool` login has root-equivalent
Docker access.

```json
"groups": { "group:cipool-operators": ["operator@example.com"] },
"ssh": [
  { "action": "accept", "src": ["group:cipool-operators"], "dst": ["autogroup:self"], "users": ["cipool"] }
]
```

That rule covers an untagged controller and untagged workers owned by the same user. A tagged controller needs
its own rule: Tailscale allows `autogroup:self` as a destination only when every source is a user or group, and a
tagged device may only reach other tagged devices. Give the workers a tag of their own, add it under `tagOwners`,
and make sure each worker carries it (set the tag in the admin console, or pass `--advertise-tags` to
`tailscale up` with every other flag repeated, because `tailscale up` refuses to change flags on a node that is
already up). `--advertise-tags` replaces the worker's whole tag list, so the value must name every tag the worker
already carries plus the new one, comma-separated (`--advertise-tags=tag:existing,tag:cipool-worker`); a tag left
out is removed.

```json
"ssh": [
  { "action": "accept", "src": ["group:cipool-operators"], "dst": ["autogroup:self"], "users": ["cipool"] },
  { "action": "accept", "src": ["tag:cipool"], "dst": ["tag:cipool-worker"], "users": ["cipool"] }
]
```

Tagging a worker moves it from its user to the tag, so the untagged rule no longer covers it. Only when the workers
are tagged and the controller is not, add a rule for the same group:
`{ "action": "accept", "src": ["group:cipool-operators"], "dst": ["tag:cipool-worker"], "users": ["cipool"] }`.

An SSH rule alone does not let the controller connect: Tailscale also needs a grant for network access to port 22.
If your policy does not already allow that traffic, add the grant that matches each SSH rule you use:

```json
"grants": [
  { "src": ["group:cipool-operators"], "dst": ["autogroup:self"], "ip": ["tcp:22"] },
  { "src": ["tag:cipool"], "dst": ["tag:cipool-worker"], "ip": ["tcp:22"] },
  { "src": ["group:cipool-operators"], "dst": ["tag:cipool-worker"], "ip": ["tcp:22"] }
]
```

Tailscale SSH skips `authorized_keys`, so the bootstrap's `restrict` and `from=` options do not apply on those
workers.

## Tag machines as CIPool workers

Discovery lists every Linux and macOS device on the tailnet. To make clear which devices are CIPool workers, tag them
and tell the controller which tag to require. Only devices carrying that tag can then be enabled, configured or given
jobs. Other devices stay visible on **Workers** as read-only **Not a worker** rows, hidden by the **Registered workers
only** filter. Workers added over SSH, listed in `[ssh_hosts]` or defined under `[kubernetes_workers]` are not
affected.

1. **Create the tag.** In the Tailscale admin console, open **Access controls** and add the tag under `tagOwners`, for
   example `"tag:cipool-worker": ["group:cipool-operators"]`. Use a tag that marks CIPool workers only.
2. **Tag each worker.** Open **Machines**, choose the device, select **Edit ACL tags** and add `tag:cipool-worker`.
   Alternatively, on the device, run `tailscale up --advertise-tags=tag:cipool-worker` with every flag it already uses,
   naming every tag it already carries. Tagging moves the device from its user to the tag, so update the SSH rule and
   grant described in [workers that run Tailscale SSH](#workers-that-run-tailscale-ssh).
3. **Require the tag.** In the controller's `config.toml`, set `tailscale_worker_tags = ["tag:cipool-worker"]` and
   restart the controller. Several tags may be listed; any one of them makes a device a worker. An empty list (the
   default) admits every Linux and macOS device, as before.
4. **Refresh the inventory.** Select **Refresh inventory** on **Workers** or run `cipool discover`. Discovery reads
   each device's tags again, so a newly tagged device becomes configurable without a restart. `cipool machines` shows a
   `worker` column (`no` for an untagged device).
5. **Enable it.** On **Workers**, set the worker login, select **Check connection**, then **Enable worker**. A
   worker enabled before the tag was required, and still untagged, takes no new jobs until it is tagged; drain it with
   `cipool machine NAME --disable` or tag it.

Removing the tag from a device and refreshing the inventory stops new runners from starting on it, as draining does.
Running jobs finish, and a runner that is already waiting can still take one job before it exits after
`idle_timeout_s`.

## Verify

- `cip status` (or `cipool status`) reports `tailscale: connected`.
- **Refresh inventory** on **Workers** lists your Linux and macOS peers, switched off until you give them slots.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Status says **not installed** | No Tailscale CLI or daemon socket was found. On a host install, set `CIPOOL_TAILSCALE`; in Compose, check that the sidecar is running. |
| Status says **logged out** | The key was already used, expired, or never seeded. Create a new one-time key, seed it, and restart the sidecar. |
| The worker check says the SSH login failed on a Tailscale SSH worker | The policy has no `accept` rule for `cipool`. Add the rule above. |
| A removed node is still listed | Peers that were never enabled drop off once Tailscale has not listed them for `stale_node_days` (default 7). |
| Discovery lists no peers on Kubernetes | The base manifests have no Tailscale. Add the sidecar component. |
