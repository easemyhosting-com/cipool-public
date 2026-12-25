# Run cipool on K3s

The Kubernetes deployment runs the cipool scheduler and dashboard. It uses one replica and a persistent
volume for SQLite and optional GitHub App credentials. A fresh database starts in dry run. The pod needs
no Kubernetes API token or Docker socket unless you also use a cluster as a worker
([Kubernetes namespace as a worker](#kubernetes-namespace-as-a-worker)). The dashboard listens on loopback and is accessible through
Kubernetes port forwarding.

## Choose where jobs run

| Execution target | GitHub runner | cipool support |
|---|---|---|
| A fixed machine with Docker | A one-job runner container launched by cipool, locally or over SSH | The existing shared pool |
| A Kubernetes namespace, including K3s | A one-job runner pod launched by cipool with `kubectl run --stdin` | Opt-in `[kubernetes_workers]` backend, tested on a throwaway local cluster only ([below](#kubernetes-namespace-as-a-worker)) |
| Kubernetes, including K3s | ARC runner scale sets launch Kubernetes pods. ARC offers Kubernetes and Docker-in-Docker job execution modes. Both still run on Kubernetes. | Run ARC alongside cipool under a distinct scale-set name, such as `k3s-ci`. Select it with `runs-on: k3s-ci`. |
| Directly on a machine | Install the GitHub Actions runner application on the host OS | GitHub can schedule to its custom labels. cipool does not provision these runner processes. |

The ARC scale-set name and bare-metal runner labels should stay separate from cipool's `fleet` labels.
cipool owns admission and priority for the Docker pool. ARC owns pod creation, scaling and runner capacity
for its scale set. GitHub assigns matching jobs. A K3s node that also runs a separate Docker daemon can
be an SSH worker if you want CI containers there. K3s's default containerd runtime alone does not provide
the Docker interface cipool's executor uses.

Start with the existing Docker pool. For pod-based capacity that shares cipool's queue and priorities, add a
namespace as a worker; for capacity GitHub schedules on its own, run ARC alongside.
Use the host-installed runner only where workloads specifically need direct OS access.

Official documentation: [ARC overview](https://docs.github.com/en/actions/concepts/runners/actions-runner-controller),
[runner scale sets](https://docs.github.com/en/actions/how-tos/manage-runners/use-actions-runner-controller/deploy-runner-scale-sets),
[install a runner on a machine](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners).

## Deploy the control plane

1. Build the repository's root `Dockerfile` and make the image available to the cluster. The manifest's
   `cipool:local` is a placeholder for a local image import, such as `k3d image import cipool:local -c CLUSTER`.
   For a registry deployment, set the image in your Kustomize overlay to your immutable image digest.
   The control-plane image is separate from the runner image required before going live.
2. Register Docker workers in the dashboard, or declare them under `[ssh_hosts]` in the private ConfigMap overlay.
   The example is `deploy/kubernetes/config.example.toml`. Use one stable name per worker and a DNS name or
   IPv4 address reachable from the pod. Dashboard registrations persist on the SQLite volume.
   Pods need network reachability to the workers. The base manifests do not join a tailnet. For tailnet-only
   workers, add the opt-in [Tailscale sidecar](#tailscale-sidecar). Do not declare the same host through multiple aliases. Drain active runners before
   removing or renaming a host.
3. For real workers, supply the `cipool-ssh` Secret in the `cipool` namespace with keys `id_ed25519` and
   `known_hosts`. Verify host fingerprints through a trusted channel. Use a dedicated SSH login with the
   Docker access needed on the worker. Treat that login as privileged on the worker. Supply GitHub token
   files separately in the optional `cipool-tokens` Secret keyed by login, or configure the GitHub App.
   Keep the Secret's `defaultMode: 0440` and set `fsGroup` equal to `runAsGroup` (both 10001 in
   `workload.yaml`): cipool refuses token files that other users can read, and accepts a root-owned, group-only
   file only when its group is the process's own primary group. A supplementary group is not enough, because
   cipool cannot tell whether other users share it.
   Keep credentials out of the ConfigMap, Git, and image build context. The Kubernetes image includes SSH
   and OpenSSL and supports the App and token-file authentication paths.
4. On a cluster with a default storage class, such as K3s with its default local-path provisioner, run:

   ```sh
   kubectl apply -k deploy/kubernetes
   kubectl -n cipool rollout status deployment/cipool
   kubectl -n cipool port-forward deployment/cipool 8787:8787
   ```

Open `http://127.0.0.1:8787`. Use local port 8787 because the dashboard validates the Host header.
Keep the port-forward on its default loopback address. No Service or Ingress is needed for the dashboard.

If you already run the dashboard behind an authenticating HTTPS reverse proxy, set
`CIPOOL_DASHBOARD_URL` to its public HTTPS origin. The controller then also accepts requests whose `Host` is
exactly that origin's host and whose `Origin` (when sent) is exactly that origin, so the proxy must forward the
public `Host` header unchanged when passing public requests directly. A proxy that intentionally rewrites both
`Host` and `Origin` to the controller's loopback origin may keep doing so; `CIPOOL_DASHBOARD_URL` still sets the
external callback origin. Writes still need the `X-CiPool` header. The GitHub App creation flow returns to
`/github/app/callback` on that public origin. Keep the callback behind the same authentication as the dashboard
and exclude its query string from every proxy access log. For a local port-forward, leave this variable unset.

The pod also serves Prometheus metrics on port `9464`, bound to loopback by default. For an in-cluster
scrape, bind it to the pod network and restrict access to the cluster's Prometheus workload. The
metrics listener is separate from the dashboard and reports HTTP request count and duration with
fixed, low-cardinality route labels. To export request
spans over OTLP/HTTP, set `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (or the standard base
`OTEL_EXPORTER_OTLP_ENDPOINT`) in the deployment. Spans include only the HTTP method, normalized route,
status code and duration; request headers, query strings and bodies are not recorded. Leave the
endpoint unset when no OTLP collector is configured.

Continue with first-time onboarding below. Live mode persists on the volume. Keep one replica for
SQLite and back up the volume before migration. K3s local-path volumes stay on a node, so plan
recovery accordingly.

The pod uses `fsGroupChangePolicy: OnRootMismatch` to preserve the App key and billing token files at
`0600` on an initialized volume. When migrating to a different storage driver or restoring a volume,
verify that the controller owns the App files and that they still have mode `0600` before checking GitHub access.

## Tailscale sidecar

The opt-in component `deploy/kubernetes/components/tailscale` adds the Compose deployment's Tailscale sidecar to the
pod, so the controller can reach tailnet workers over SSH and discover peers. The base `deploy/kubernetes` does not
include it. `deploy/kubernetes-tailscale` is the base plus the component; a private overlay normally adds the
component itself:

```yaml
resources:
  - ../path/to/deploy/kubernetes      # or a remote ref to it
components:
  - ../path/to/deploy/kubernetes/components/tailscale
```

What it adds:

| Object | Purpose |
|---|---|
| `tailscale` init container with `restartPolicy: Always` | A native sidecar: starts before the controller and keeps running. Same image and digest as `deploy/docker/compose.yaml`. Needs Kubernetes 1.29 or later (K3s v1.29+). |
| `emptyDir` at `/var/run/tailscale` | The tailscaled socket, read-only in the controller, which gets `CIPOOL_TAILSCALE_SOCKET`. |
| `cipool-tailscale-state` Secret (empty) | The node's Tailscale state (`TS_KUBE_SECRET`). tailscaled fills it in; re-applying the manifest does not clear it, and Flux creates it only once. |
| `cipool-tailscale` ServiceAccount, Role, RoleBinding | `get`, `update` and `patch` on that one Secret, nothing else. The token is mounted only into the sidecar; the controller still has none. |
| `cipool-tailscale-serve` ConfigMap | Copies of `deploy/docker/serve/off.json` and `dashboard.json`. Serve is off. |

The controller container is unchanged: uid 10001, read-only root filesystem, all capabilities dropped, no privilege
escalation. Only the sidecar has extra privileges.

### Kernel mode, and why not userspace

The sidecar runs tailscaled in kernel mode (`TS_USERSPACE=false`), as in Compose. It creates `tailscale0` and its
routes in the pod's network namespace, so the controller's ordinary `ssh` reaches tailnet workers with no changes. The
sidecar runs as root with `NET_ADMIN` and `NET_RAW` (all other capabilities dropped, not privileged) and a `hostPath`
mount of the single device `/dev/net/tun` (type `CharDevice`). That is not allowed under the Pod Security
`baseline` or `restricted` levels, so the namespace must not enforce them. K3s enforces none by default.

Userspace mode would need no capabilities and no host device. But tailnet addresses would then be reachable only
through tailscaled's SOCKS5/HTTP proxy or `tailscale nc`, so every controller SSH command would need a
`ProxyCommand`, and LAN workers would need to be told apart from tailnet workers. That is a controller change, not
a manifest change, so it is not offered yet. It is the option to choose if the cluster enforces Pod Security
`baseline`.

### Set it up

1. Create a Tailscale auth key as for [Compose](DOCKER.md#tailscale-auth-key): not reusable, not ephemeral,
   pre-approved and preferably tagged. Store it as the `cipool-tailscale-auth` Secret with the key `ts_authkey`:

   ```sh
   kubectl -n cipool create secret generic cipool-tailscale-auth --from-file=ts_authkey=PATH_TO_KEY_FILE
   ```

   It is mounted at `/run/cipool/tailscale/ts_authkey` in the sidecar only (`TS_AUTHKEY=file:...`) and used for the
   first login only (`TS_AUTH_ONCE=true`). The volume is optional, so delete the Secret once the node has logged in.
2. Apply your overlay (or `kubectl apply -k deploy/kubernetes-tailscale`) and wait for the rollout. The sidecar's
   startup probe waits for tailscaled's socket, not for a login, so the controller starts even when the tailnet is
   unreachable; setup then shows Tailscale as logged out.
3. Check the node: `kubectl -n cipool exec deployment/cipool -c cipool -- tailscale --socket
   /var/run/tailscale/tailscaled.sock status`. Workers that run Tailscale SSH need the same tailnet SSH rule as in
   [Compose](DOCKER.md#workers-that-run-tailscale-ssh).

Deleting the `cipool-tailscale-state` Secret logs the node out; the next start needs a new auth key. Keep one
replica: the node's identity is in that Secret, and the Deployment uses `Recreate`.

### Tailscale Serve

`TS_SERVE_CONFIG` points at `/etc/cipool-serve/off.json`, which serves nothing. `dashboard.json` sends tailnet HTTPS
(for example `https://cipool.example.ts.net`) to a sign-in proxy on `127.0.0.1:4180`, which this component does not
include yet, so do not switch to it until the pod has one (the remote-access container from Compose). Serve must
never point at the dashboard itself. The dashboard stays on the pod's loopback; never expose it with a Service of
type `LoadBalancer` or `NodePort`, or an Ingress.

### Verification status

The sidecar joined a real K3s pod's tailnet, stored its identity in the state Secret, and discovered peers.
Keep `TS_ACCEPT_DNS=false` so the pod resolves Kubernetes services. Accepting Tailscale DNS on K3s
prevented the sidecar from reaching the Kubernetes API after restart. With the cluster resolver enabled,
CIPool prefers the tailnet IPv4 address of discovered peers. Pin the worker's host key under that address.
For existing or manually configured workers, replace MagicDNS-only addresses with verified tailnet IPv4 addresses
or configure a cluster resolver that can resolve those names. Drain the worker before changing its connection.
A full SSH worker connection check still needs a verified host key and an authorized worker login.

## Kubernetes namespace as a worker

**Status: tested on a throwaway local cluster; never run a real job.** Unit tests use a fake `kubectl`. On
2026-12-01 the backend was also driven against a throwaway single-node k3d cluster (k3s v1.36.4) with the RBAC
example above applied and a service-account kubeconfig, using a stand-in image at the runner entrypoint path (the
digest check was bypassed for that local image only). Verified there: the connection check reported `ready`; Pod
Security `restricted` admitted the pod; it ran as uid 1001; the full fake JIT line (380 characters) reached the
entrypoint over stdin; the line appeared in neither the pod object, the container log nor the node's pod log
files; `list` showed the running pod and dropped it once it finished; `stop` deleted it; and the Role denies
reading pod logs. A second pass on a throwaway k3d cluster the same day used the real runner image built from
`runner/` (release target, imported into the cluster; digest check bypassed for it only) with `read_only_root`, a
fake JIT line, and both `scratch_medium` values. Restricted admitted both pods; the emptyDirs were owned by group
1001 through `fsGroup`; the entrypoint wrote `.cipool/.runner` without error; the listener started and exited only
because the fake config is not valid. `stop` removed a Succeeded and two Failed pods and returned for a pod that
never existed. It waited for a pod with a 40-second grace period and returned once the pod was gone, and raised
after 60 seconds for a pod with a 150-second grace period, which was still terminating. Not yet verified: a real
GitHub job, image pulls from GHCR, the owner's cluster, in-cluster credentials, and clusters older than 1.36. Run
a canary in a test namespace before trusting it.

A `[kubernetes_workers.<name>]` table turns one namespace into one worker. Each job becomes one pod; the cluster
scheduler picks the node, and the configured slots cap how many pods run at once. The worker shares the pool's
queue, priorities, allow-lists and dry run with the Docker workers.

The admission policy `cipool-runner-pod-policy` enforces these rules on pods in namespaces labelled `cipool.example.io/runner-namespace=true`:

- `activeDeadlineSeconds` must be between 1 and 432000. CIPool defaults to 432000 seconds (five days).
  Set `[runner] max_job_seconds` to a lower value for Kubernetes. Roll out a controller that sets the field
  before applying this version of the admission policy.
- `automountServiceAccountToken` must be `false`.
- The ServiceAccount must be `default` or unset.
- No projected ServiceAccount token volume.
- No Secret volume, and no projected source that is a Secret.
- No environment variable from a Secret (`valueFrom.secretKeyRef`) and no `envFrom` `secretRef`, in containers and in initContainers.

A custom runner spec must meet every rule above, or its pods will be refused, including the Secret rules for initContainers.

1. **Install `kubectl` where the controller runs.** The controller image does not ship it, so a controller in a
   container, including one in this cluster with `in_cluster = true`, needs an image you build on top of it with
   `kubectl` added. Version 1.31 or later on the cluster is assumed (see the attach note below).
2. **Create the runner namespace and the controller's identity.** Review and apply the opt-in example:

   ```sh
   kubectl apply -k deploy/kubernetes-worker
   ```

   The overlay also creates the cluster-wide policy `cipool-runner-pod-policy` and labels `cipool-runners` with `cipool.example.io/runner-namespace=true`; removing that label turns the control off.

   It creates the `cipool-runners` namespace with Pod Security `restricted` enforced, a pod-count quota (keep it
   at or just above the worker's slots), a NetworkPolicy that denies ingress to runner pods, and the
   `cipool-pod-launcher` ServiceAccount bound to a Role with only:

   | Resource | Verbs | Why |
   |---|---|---|
   | `pods` | create, get, list, watch, delete | `kubectl run` creates the pod and watches it start; `list` finds cipool's pods and any pod without CIPool identity; reap deletes cipool's pods |
   | `pods/attach` | create | `kubectl run --stdin` attaches to write the JIT config |

   No ClusterRole, no secrets, no exec, no logs. Clusters older than 1.31 authorise the WebSocket attach as `get`;
   add `get` on `pods/attach` there if attach is refused. Use a namespace that nothing else runs in: anyone who
   can attach to or exec into pods there can read a runner's JIT config. Keep Secrets and extra ServiceAccounts
   out of it too: the Role cannot read Secrets through the API, but a pod it creates can mount any Secret or use
   any ServiceAccount in the namespace, and the controller can attach to that pod. The example creates none apart
   from `cipool-pod-launcher`, whose token is not mounted.
3. **Give the controller a credential.**
   - *Controller outside the cluster:* write a kubeconfig for `cipool-pod-launcher` with a short-lived token
     (`kubectl create token cipool-pod-launcher -n cipool-runners --duration=24h`) and keep it owner-only, like the
     token files. Rotate it before it expires. Such a token cannot be revoked on its own, and a new one does not
     invalidate the old one. A stolen credential can also start a pod that runs as `cipool-pod-launcher` and
     keeps a refreshed token for as long as it runs. After a suspected compromise, work in this order. If Flux,
     Argo CD or another GitOps tool applies these manifests, suspend its reconciliation first (for example
     `flux suspend kustomization NAME`, or turn off automated sync) and resume it only after the last step;
     otherwise it can recreate a binding or the ServiceAccount before the compromised pods have terminated. First
     take away pod creation: `kubectl -n cipool-runners delete rolebinding cipool-pod-launcher` (and any other
     binding that lets someone create pods there), and confirm
     `kubectl -n cipool-runners auth can-i create pods --as=system:serviceaccount:cipool-runners:cipool-pod-launcher`
     prints `no`. The runner namespace is dedicated to this worker. Before using namespace recreation, verify that
     `cipool-runners` contains no controller, Tailscale component, or unrelated workload: this recovery deletes
     every object in that namespace. Do not apply it to the shared `cipool` namespace. The old procedure waited the
     API server's `--request-timeout` plus 30 seconds, deleted pods and relied on two empty listings; that timing
     bound was not verified and is retained here only as historical context, not as a recovery assurance.

     **Dedicated runner namespace recovery (destructive; not yet verified on a cluster):** stop the controller or
     disable this worker so it cannot recreate the namespace or submit new work. If GitOps manages the worker
     overlay, suspend reconciliation until the final step. For an in-cluster controller, stop its Deployment as
     described in the in-cluster recovery section below; do not delete or recreate its shared ServiceAccount as
     part of the runner namespace procedure. Reconfirm the namespace contains only disposable runner-worker
     resources, then request deletion and wait for the namespace object to disappear:

     ```sh
     kubectl delete namespace cipool-runners --wait=true --timeout=300s
     ```

     If deletion times out or the namespace remains terminating, stop and investigate finalizers and remaining
     resources. Do not force-finalize the namespace or restore the worker identity while deletion is incomplete.
     Once the namespace is gone, **restore into a new namespace name; do not recreate `cipool-runners`.** Kubernetes
     stores pods by namespace name, not by namespace UID. A pod `CREATE` that passed authorization and admission
     before the deletion can still be written after a namespace with the same name exists again, and it would then
     land in the restored namespace. Waiting for deletion does not bound such a request, and this runbook has no
     verified way to drain requests already in flight on the API server, so reusing the old name is not a recovery
     gate. Leave `cipool-runners` absent, and if it reappears, delete it again and investigate. An absent Namespace
     object is not enough on its own: a pod create admitted while the namespace was still active can be stored
     after the Namespace object is removed, because the namespace lifecycle check runs only at admission. Before
     continuing, confirm that no pods exist under the old name; `kubectl get pods -n cipool-runners` must list
     none. If it lists any, delete them with `kubectl -n cipool-runners delete pods --all`, investigate, and
     repeat the check until it lists none. Create a recovery
     overlay outside `deploy/kubernetes-worker` that renames the namespace (for example `cipool-runners-r2`; pick
     a name never used before):

     ```yaml
     # kustomization.yaml in your recovery overlay directory
     apiVersion: kustomize.config.k8s.io/v1beta1
     kind: Kustomization
     namespace: cipool-runners-r2
     resources:
       - ../path/to/deploy/kubernetes-worker   # plus any components your worker overlay uses
     patches:
       - target: {kind: Namespace, name: cipool-runners}
         patch: |-
           - op: replace
             path: /metadata/name
             value: cipool-runners-r2
     ```

     Render it with `kubectl kustomize` and check that every namespaced object and the RoleBinding subject name the
     new namespace. Create only the namespace and the cluster-wide admission guard first. In the rendered output
     only the Namespace carries the runner-namespace label, so the selector applies it alone:

     ```sh
     kubectl kustomize RECOVERY_OVERLAY > rendered.yaml
     kubectl apply -f rendered.yaml --selector cipool.example.io/runner-namespace=true
     kubectl apply -f deploy/kubernetes-worker/policy.yaml
     ```

     Before restoring a credential or RoleBinding, confirm the new namespace has label
     `cipool.example.io/runner-namespace=true`, that `cipool-runner-pod-policy` and its binding exist, and that a
     server-side dry run of a pod requesting `automountServiceAccountToken: true` in the new namespace is rejected
     by that policy. If any check fails, keep the worker and controller stopped and repair the guard first. Once
     enforcement is verified, run `kubectl apply -f rendered.yaml` to restore the launcher ServiceAccount and
     RoleBinding in the new namespace. Change the worker's `namespace` in the controller config to the new name,
     and point GitOps at the recovery overlay so it does not recreate `cipool-runners`. For an external
     controller, issue a fresh token and kubeconfig for the new namespace. For `in_cluster = true`, restore the
     dedicated controller identity and its binding using the separate in-cluster instructions below; with the
     Tailscale component, follow its separate re-enrolment procedure. Resume GitOps reconciliation and restart the
     controller only after these checks. This sequence has not been validated on a cluster; verify it first in an
     isolated disposable namespace. A pod may continue running while namespace deletion is in progress. After
     recovery, keep checking that `cipool-runners` stays absent and that `kubectl get pods -n cipool-runners`
     still lists no pods, and investigate unexpected objects in the new namespace.
   - *Controller in the same cluster, without the Tailscale component:* set `in_cluster = true`, give the
     controller pod a dedicated ServiceAccount, `cipool-controller` in the `cipool` namespace, and set
     `automountServiceAccountToken: true` on that pod. That ServiceAccount belongs in your controller overlay
     (next to `deploy/kubernetes`), not in the worker overlay. Bind the launcher Role to it by adding
     `components: [components/in-cluster]` to your worker overlay; that component replaces the RoleBinding subject
     with `cipool-controller` in `cipool`. Do not bind the `default` ServiceAccount, which the base workload
     otherwise runs as: Deleting a ServiceAccount invalidates the tokens issued for it, and that holds for `default` too. Kubernetes recreates `default` at once, and a pod still running as `default` can then obtain a new token, so the controller must not run as `default`. kubectl uses the pod's token when no kubeconfig file exists. This gives the controller pod an API
     credential it does not have today; prefer a kubeconfig file if the controller can reach the API another way.
     The connection check for this identity is
     `kubectl -n cipool-runners auth can-i create pods --as=system:serviceaccount:cipool:cipool-controller`.
   - *Controller in the same cluster, with the Tailscale component:* do not give the controller its own
     ServiceAccount. The pod already runs as `cipool-tailscale`, the sidecar's projected token is issued for the
     pod's ServiceAccount, and only `cipool-tailscale` may read the `cipool-tailscale-state` Secret, so changing
     the pod's ServiceAccount breaks the sidecar. Instead, change the RoleBinding subject to `cipool-tailscale` in
     namespace `cipool` (do not use the `in-cluster` component, which names `cipool-controller`), and mount the
     pod's token into the `cipool` container too, for example the sidecar's `tailscale-api` volume at
     `/var/run/secrets/kubernetes.io/serviceaccount`. The trade-off: the controller container then holds the
     sidecar's rights as well as the launcher's, and can read and change the node's Tailscale state Secret, which
     holds its machine and node keys. Use a kubeconfig file instead if that is not acceptable. In the steps below,
     the controller's ServiceAccount is `cipool-tailscale`, and the check uses
     `--as=system:serviceaccount:cipool:cipool-tailscale`. This kubectl path is not verified: the mount and the API call from the controller container have not been tested on a cluster.
   - *Recovering an in-cluster controller:* after a suspected compromise, follow the same order for both
     identities. Suspend GitOps reconciliation. If the controller is running, run `cipool mode dry` inside its
     container and confirm with `cipool status` before stopping it. Mode persists on the controller volume.
     If you cannot confirm dry run, keep the controller stopped until you can arrange a dry-run restart.
     Delete the RoleBinding
     (`kubectl -n cipool-runners delete rolebinding cipool-pod-launcher`), confirm
     `kubectl -n cipool-runners auth can-i create pods --as=system:serviceaccount:cipool:cipool-controller`
     prints `no`, and stop the controller (`kubectl -n cipool scale deployment/cipool --replicas=0`). With the
     Tailscale component, also check `--as=system:serviceaccount:cipool:cipool-tailscale` and remove any remaining
     binding that grants it pod creation. Recover only the dedicated runner namespace using the namespace
     recovery procedure above (delete it and restore under a new name); do not delete the shared `cipool` namespace, which contains the controller and
     Tailscale state. Wait for the controller pod to terminate before deleting its dedicated ServiceAccount. For
     `cipool-controller`, restore it from the controller overlay; restore the launcher and binding from a worker
     overlay that includes `components/in-cluster` (`kubectl apply -k deploy/kubernetes-worker` alone binds only
     `cipool-pod-launcher`). For the Tailscale component, do not recreate `cipool-tailscale` or its shared state as
     part of runner namespace recovery; follow its separate re-enrolment procedure below. Keep the controller
     stopped and GitOps suspended until identities and admission enforcement are checked. This procedure has not
     been verified on a cluster.
     > **NOT VERIFIED on a cluster or in an isolated tailnet.** With the Tailscale component, re-enrol the node before the controller resumes:
     > 1. Keep the controller stopped (`replicas=0`) and GitOps reconciliation suspended, as above.
     > 2. In the Tailscale admin console, delete the old `cipool` node (a logout does not remove it), and revoke any unused auth keys created for it.
     > 3. Create a new auth key: not reusable, not ephemeral, pre-approved, tagged.
     > 4. Replace the key Secret: `kubectl -n cipool delete secret cipool-tailscale-auth --ignore-not-found`, then `kubectl -n cipool create secret generic cipool-tailscale-auth --from-file=ts_authkey=PATH_TO_KEY_FILE`.
     > 5. Delete the old state: `kubectl -n cipool delete secret cipool-tailscale-state`. Re-applying the overlay recreates it empty, so tailscaled has no old identity and logs in with the new key.
     > 6. Re-apply the controller overlay that includes the Tailscale component, with `replicas: 0` held by a temporary patch in your overlay. This recreates the `cipool-tailscale` ServiceAccount, the Role, the RoleBinding, the empty state Secret and the sidecar definition without starting the pod. Confirm `kubectl -n cipool get secret cipool-tailscale-state` exists.
     > 7. Scale to 1 (`kubectl -n cipool scale deployment/cipool --replicas=1`). The sidecar and the controller start together in one pod. Check `kubectl -n cipool exec deployment/cipool -c cipool -- tailscale --socket /var/run/tailscale/tailscaled.sock status` and confirm in the admin console that exactly one new `cipool` node exists and the old one is gone. If not, scale back to 0 and investigate.
     > 8. Remove the temporary `replicas: 0` patch, resume reconciliation, and optionally delete `cipool-tailscale-auth`, since the key has been used.
4. **Declare the worker** in the controller config and restart it:

   ```toml
   [kubernetes_workers.cluster-a]
   kubeconfig = "/etc/cipool/kubeconfig-runners"   # absolute path; or in_cluster = true
   context = "runners"                              # optional, needs kubeconfig
   namespace = "cipool-runners"                     # default and kube-* are refused
   slots = 2                                        # 1-32
   class = "opportunistic"                          # or always_on
   arch = "x64"                                     # optional: x64 or arm64; sets the node selector and runner label
   requests = { cpu = "1", memory = "2Gi" }         # optional: cpu, memory, ephemeral-storage
   limits = { memory = "4Gi" }                      # optional
   scratch_medium = "memory"                        # optional: memory or disk, used only with read_only_root
   egress_gate = ["192.0.2.10:6443", "169.254.169.254:80"]  # optional (required for live): this worker's
                                                    # API server plus other prohibited endpoints; runners wait
                                                    # until every one is denied from inside the pod
   priority_class = "cipool-runner"                 # optional: an existing PriorityClass for runner pods
   ```

   An invalid table stops the controller at start. The worker arrives disabled; enable it in the dashboard. The
   config owns its slots, class and arch, so change those here, not in the dashboard. Removing the table disables
   the worker. `kubeconfig`, `in_cluster`, `context` and `namespace` cannot change while the worker has runners
   that are not gone: the controller refuses to start, because cleanup would look for their pods in the wrong
   place. Drain the worker and wait for its runners to finish, or add the new target under a new worker name.

   Pod resources: when the table sets no `limits`, the runner container gets the `[runner]` `memory` and `cpus`
   as limits (`4g` becomes `4Gi`, `4096m` becomes `4096Mi`, `2` becomes `2000m`), the same values Docker passes to
   `--memory` and `--cpus`. When `[placement]` is enabled, its per-runner budget replaces them, as on Docker. When
   the table also sets no `requests`, requests equal those limits. A `limits` table replaces the `[runner]` values
   entirely; a `requests` table is kept as written, so keep it at or below the limits.
5. **Check the connection** in the dashboard. It runs `kubectl auth can-i create pods` and the same for
   `pods/attach`: `ready` when both are allowed, `worker_access` when RBAC refuses one, `unreachable` when the API
   does not answer.

Differences from the Docker path:

- The JIT config travels kubectl's stdin, then the API server and kubelet attach streams, then the container's
  stdin. It is never in the pod spec, environment, annotations or kubectl's argv.
- Docker runners use `--log-driver none`; pod logs are kept by the kubelet and readable with `pods/log` (not granted
  to the controller). The runner prints job progress, not the JIT config.
- `cipool maintain` skips Kubernetes workers; the cluster pulls and garbage-collects images.
- CPU and memory headroom are not sampled; the requests above let the scheduler place pods sensibly. When no node can
  take a runner pod, or its container cannot start, the Workers page shows the reason from the pod's own status.
- If the controller restarts mid-job, the kubectl attach ends but the pod keeps running, as a Docker container
  does when its client exits. Its pod still holds the namespace's pod quota, so the startup readiness probe reports
  `unknown`. With an unchanged saved approval, the controller returns to live mode at once and holds only that worker
  out of placement. It re-probes the worker and adds it back once the probe passes after the pod ends
  ([live mode and startup](REFERENCE.md#live-mode-and-startup)).
- With `read_only_root`, a runner pod ends with status `Error` (exit code 2) after a successful job: on shutdown the
  listener deletes its `.runner` and `.credentials` links in the read-only runner directory, which fails. The job's
  result in GitHub is unaffected and CIPool does not count it as a failed launch. The listener replaces the entrypoint
  (`exec`) so that no wrapper process keeps the JIT config, so the wrapper cannot correct the exit code.
- Size runner `limits.cpu` for the node: a runner pod that may use most of a small node's CPUs can starve the
  controller and the cluster's own components when they share that node. Give the controller a CPU request that
  reflects its share.

### Runner priority

On a full node, a runner pod can hold the CPU that another workload needs to start, including the controller after
a restart. To make runners yield, add the opt-in component `deploy/kubernetes-worker/components/priority` to your
worker overlay and set `priority_class = "cipool-runner"` in the worker table. The component creates a PriorityClass
with value `-1` and `preemptionPolicy: Never`, so a waiting runner never evicts another pod. Pods without a class get
priority `0`, unless the cluster has a PriorityClass with `globalDefault: true`; then they get its value. Check with
`kubectl get priorityclass`, and if that value is `-1` or lower, use a runner class below it.

- **An evicted runner's job fails.** Kubernetes may stop a running job to place a pod of higher priority. Leave the
  setting out if jobs matter more than the other workloads on the node.
- You can name your own class. Give it a value below the workloads it should yield to. CIPool cannot read the value
  with its pod-only credential; it refuses only `system-` names, which would put runners above everything else.
- The class must exist first. Otherwise the API refuses every runner pod, and the readiness check `k8s_admission`
  fails and says so.
- Setting, changing or removing `priority_class` changes the worker's identity and voids a saved live approval, like
  any other change to the table. Upgrading without setting it does not.

### Size a worker from observed jobs

Compare node capacity with node allocatable CPU and memory. Allocatable already reflects the configured
kubelet reservations. Within allocatable, budget for the controller, other pods, and all runner slots that
can be busy at once. CPU and memory requests affect scheduling, while limits cap what a job can use. A tight CPU limit
can slow a build through throttling. A tight memory limit can kill it. Account for memory-backed scratch and node
disk space for disk-backed scratch.

Use **Recommendations** or `cipool recommend` for per-worker job timings where CIPool has a runner match, and
`cipool sizing` for each job's measured memory and CPU. For live pod and node figures on the Workers page, see
[live use on Kubernetes](SIZING.md#live-use-on-kubernetes): off until you name a source for the worker. Pod figures need a
right in the runner namespace, node figures a cluster-wide one or a Prometheus.
Compare them with sustained CPU use, CPU throttling, memory use, and pod evictions in your cluster metrics.
If the node has insufficient room for the kubelet and OS during busy periods, review kubelet `systemReserved`
and `kubeReserved` with the cluster operator. On 2 vCPU nodes in one canary, jobs took 3.4–10.5 times as
long as on hosted runners. Review jobs approaching 40 minutes or the workflow timeout. Compare repeated
runs of the same job with the same worker configuration before using the history to guide placement. Use
a larger worker only if it meets the job's labels, repository access and capacity requirements. Keep heavy
jobs on GitHub-hosted runners when eligible workers lack headroom.

### Runner hardening

The `[runner]` setting `read_only_root = true` (see [DOCKER.md](DOCKER.md#read-only-root-filesystem)) also applies
to pods. It is off by default, and the pod spec is then unchanged. When it is on, the runner container gets
`readOnlyRootFilesystem: true`, `HOME=/home/runner/_home`, and an `emptyDir` with `sizeLimit` set from
`tmpfs_size` (`1g` becomes `1Gi`) at each path Docker gets a tmpfs at: `/tmp`, `/home/runner/_work`, `_diag`,
`_home` and `.cipool`. The pod also sets `fsGroup` to the runner GID (`fsGroupChangePolicy: OnRootMismatch`), so
those volumes are group-owned by the runner, as Docker's tmpfs mounts are owned by its UID and GID.
`scratch_medium` in the worker table picks the backing:

- `memory` (default, like Docker's tmpfs): fast, and counted against the pod's memory limit. Set `limits.memory`
  with that in mind.
- `disk`: node disk. When a pod writes more than `sizeLimit`, the kubelet evicts it, and the job fails.

Pod Security `restricted` admits both. The same image requirement and breakage list apply as on Docker. The
`[runner] network` setting is Docker-only, and pods ignore it.

### Pod identity and untagged pods

Each runner pod carries these labels:

| Label | Value |
|---|---|
| `cipool` | `1` |
| `cipool.worker` | the worker name |
| `cipool.runner` | the pod name, which is also the GitHub runner name |
| `app.kubernetes.io/managed-by` | `cipool` |
| `cipool.repo` | the repository, with `/` written as `.` |

Labels are a tag, not proof. Anyone who can create pods in the namespace, including someone holding a stolen
controller credential, can copy them or leave them off. CIPool uses its runner records to track launches.

- A pod tagged for this worker that has no runner record is marked `orphan` and removed by reap, as before.
- When reconciling a Kubernetes worker, the controller also lists **every** pod in the namespace (the Role's `list` right covers
  this). It does not filter by label. A pod with no `cipool=1` label, no `cipool.worker` label, a `cipool.worker`
  that names no configured worker on the same namespace, or a `cipool.runner` label that does not match its own
  name, opens an `unidentified-pods` alert for the worker. The alert gives the count and the first five names and
  is sent to the notifier. It resolves on the first pass that finds none. A failed list leaves the alert open,
  and the worker's health is not affected. Finished pods count too: they are still evidence.
- The controller never deletes, adopts or attaches to those pods. One it did not tag may be something an
  operator placed there. Follow the suspected-compromise steps above to investigate and remove unexpected pods.

Pods created before the `cipool.runner` label existed do not carry it and are not flagged. To list the same pods
by hand:

```sh
kubectl -n cipool-runners get pods -l 'cipool!=1' -o wide        # no cipool=1 label
kubectl -n cipool-runners get pods -l 'cipool=1,!cipool.worker'   # tagged, but no worker
kubectl -n cipool-runners get pods -L cipool.worker,cipool.runner # everything, with its identity labels
```

Verified on a disposable k3d cluster with the launcher Role and synthetic pods. CIPool reported the unlabelled
pod once, left both pods in place and resolved the alert after that fixture was removed. Docker workers are
outside this audit.

### Runner egress

The worker example denies ingress to runner pods and leaves egress open. The default ingress-deny policy also selects every pod in the namespace. The opt-in component
`deploy/kubernetes-worker/components/egress` adds a NetworkPolicy for every pod in the runner namespace (not only those labelled `cipool=1`, since a pod created with a stolen credential need not carry the label). It allows DNS to
the cluster's CoreDNS (`k8s-app: kube-dns` in `kube-system`) and TCP 443 to any address outside the private, CGNAT
(tailnet) and link-local ranges, and nothing else. Jobs can then reach GitHub and other HTTPS hosts, but not
cluster services, the node's LAN, the tailnet or a cloud metadata endpoint. To use it, add
`components: [components/egress]` to your copy of `deploy/kubernetes-worker/kustomization.yaml`, or apply the
example overlay:

```sh
kubectl apply -k deploy/kubernetes-worker-egress
```

- NetworkPolicy has no effect without a CNI that enforces egress rules (Calico, Cilium; k3s's built-in policy
  controller does). Flannel on its own does not.
- Plain NetworkPolicy cannot match host names, so "443 anywhere public" is as narrow as it gets. Limiting runners
  to GitHub's domains needs a CNI with FQDN policies, such as Cilium's `toFQDNs` or Calico Enterprise's domain
  rules, or an egress proxy. Use the domain list in [DOCKER.md](DOCKER.md#egress-attach-runners-to-your-own-network).
- If your cluster DNS uses other labels, or NodeLocal DNSCache on a link-local address, change the DNS rule first.
  Otherwise jobs cannot resolve `github.com`.
- NetworkPolicy may not block traffic from a pod to the node it runs on. The
  [Kubernetes documentation](https://kubernetes.io/docs/concepts/services-networking/network-policies/) says that
  for `ipBlock` rules, traffic to and from the pod's node is always allowed, whatever its address. Services on the
  node's own addresses (kubelet, SSH, node ports, anything on a public node IP) can therefore stay reachable from
  jobs. That boundary needs host-level enforcement: firewall rules on the nodes, or a CNI host-endpoint policy.
- Rendered and checked offline only (`kubectl kustomize`, `tests/test_deploy_files.py`); never applied to a
  cluster.

Still to verify on a real cluster: that `kubectl run --stdin` delivers the line and stays attached until the runner
exits, the Role being enough on the target version, image pulls within the 5-minute start timeout, and cleanup of
finished pods by reap end to end (`stop` itself was checked on the throwaway cluster above).

## First-time onboarding on K3s

Keep the control plane in dry run throughout these steps. Use your cluster's kubeconfig and keep both
local forwards bound to loopback.

1. **Create one App from the main GitHub account.** If the controller already has an App, use that
   installation instead. Otherwise, open two terminals:

   ```sh
   kubectl -n cipool port-forward --address 127.0.0.1 deployment/cipool 8788:8788
   ```

   ```sh
   kubectl -n cipool exec -it deployment/cipool -- cipool app create --no-browser
   ```

   Open the local URL, sign in as the main account, and create the App. In GitHub, enable Device Flow
   and confirm user authorization tokens expire. The controller keeps App credentials on the state
   volume. Keep the browser approval and any device code in your own session.

2. **Connect each participating account.** Get the link with the first command below. While signed in
   as each account, install the same App and choose **Only select repositories**, starting with one
   private canary. Repeat the second command for each account, replacing `OWNER` with its login.
   Approve billing sign-in as that same account. Select **Refresh inventory** on the dashboard or run
   the third command, then confirm repo and billing both return HTTP 200.

   ```sh
   kubectl -n cipool exec deployment/cipool -- cipool app install
   kubectl -n cipool exec -it deployment/cipool -- cipool auth login OWNER
   kubectl -n cipool exec deployment/cipool -- cipool discover
   kubectl -n cipool exec deployment/cipool -- cipool auth check
   ```

3. **Choose workers from Tailscale.** A controller with local Tailscale access discovers visible peers
   when you refresh inventory, as the pod does with the [Tailscale sidecar](#tailscale-sidecar). Without the
   sidecar, the pod uses explicit inventory. Run `tailscale status` on an
   authorized tailnet machine, select the Docker hosts you want, and put only those reachable
   addresses in the private overlay's `[ssh_hosts]` table. Keep discovered or configured peers disabled
   until you choose them. After changing the private overlay, wait for Flux's `cipool` Kustomization
   to become Ready and for the controller Deployment rollout to finish before refreshing inventory:

   ```sh
   kubectl -n flux-system wait --for=condition=Ready kustomization/cipool --timeout=5m
   kubectl -n cipool rollout status deployment/cipool
   kubectl -n cipool exec deployment/cipool -- cipool discover
   ```

   Verify host fingerprints and provision dedicated SSH logins and Docker access. Supply the SSH identity
   and `known_hosts` through the private secret integration.

4. **Set the machine-wide limit.** In **Machines**, choose **Connect**, set the worker login, then
   choose **Check connection**. After Docker access is verified, open **Machine settings** and
   set **Total slots** before enabling the worker, or run:

   ```sh
   kubectl -n cipool exec deployment/cipool -- cipool machine WORKER --enable --slots 2
   ```

   Two slots means up to two concurrent runners on that machine across all repositories combined.
   Starting and waiting runners also reserve slots. Leave repository **Max slots** at its default
   zero for no additional per-repo cap.

5. **Review the repo and preview placement.** Run `cipool workflow lint FILE` and
   `cipool workflow patch FILE` in the repository checkout to review the proposed hosted fallback
   and trusted-event routing. Review all workflows that request pool labels before marking the
   repository verified. After merging the workflow changes, run:

   ```sh
   kubectl -n cipool exec deployment/cipool -- cipool repo OWNER/REPO --enable --verify-workflow
   kubectl -n cipool exec deployment/cipool -- cipool router --repo OWNER/REPO
   ```

   Keep repos you haven't opted in on their existing GitHub-hosted workflows. When a pool-routed
   job has no compatible free slot, cipool leaves it queued and shows the reason. GitHub automatically
   cancels self-hosted jobs after 24 hours in the queue. A routing change applies to new jobs, so
   it does not move an already-queued job to a hosted runner.
   See [GitHub Actions limits](https://docs.github.com/en/actions/reference/limits).

The live canary requires a verified, digest-pinned non-root stdin-bootstrap runner and separate
approval. For a namespace worker, `cipool readiness --configured` (or `cipool readiness --repo OWNER/REPO --worker
NAME --probe-egress --egress-target KIND=IP:PORT ...` with one listening fixture per category) runs the
`kubernetes-namespace` profile with the worker's kubeconfig: least-privilege access (SelfSubjectRulesReview),
a refused privileged dry run and an accepted runner dry run, then one short probe pod that proves the image pull and
egress isolation ([details](REFERENCE.md#live-mode-and-startup)). Name several namespace workers with
`[readiness] workers = [...]` and several repositories with `[readiness] repositories = [...]`. See the [GitHub App guide](GITHUB_APP.md) for permissions and troubleshooting.
