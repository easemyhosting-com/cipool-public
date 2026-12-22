# Kubernetes namespace as a worker

For the owner who wants spare cluster capacity in the pool, sharing the same queue, priorities, allow-lists and
dry run as the Docker workers. One namespace is one worker, and each job becomes one pod. This is separate from
GitHub's Actions Runner Controller (ARC), which can run beside CIPool ([choose where jobs run](../KUBERNETES.md#choose-where-jobs-run)).

> **Verification.** Unit tests use a fake `kubectl`. On a throwaway
> single-node k3d cluster (k3s v1.36.4), the backend passed the connection check, Pod Security `restricted`
> admitted its pods, the fake just-in-time config reached the entrypoint over stdin and appeared in no pod object or
> log, and `list` and `stop` behaved as designed, with both a stand-in image and the real runner image under
> `read_only_root`. Two private ARM64 GitHub Actions canaries later passed through CIPool on separate real K3s
> clusters using scoped external kubeconfigs, the egress policy, and a preloaded pinned image. Direct private-registry
> pulls from those clusters and the in-cluster identity path still need verification.

On a shared tailnet, tag the worker VM that serves the Kubernetes API. Job pods use the cluster network and
need DNS and outbound HTTPS to GitHub. See [Kubernetes workers over Tailscale](tailscale.md#kubernetes-workers-over-tailscale).

## Before you start

- A compatible `kubectl` where the controller runs. Compose and Kubernetes use the image's bundled copy.
  A host install needs it on the controller's `PATH`.
- A cluster at Kubernetes 1.31 or later (older versions need `get` on `pods/attach`).
- A controller version that sets an active deadline on runner pods. The worker admission policy rejects pods
  without a deadline. Use the controller and worker manifests from the same reviewed revision.
- The worker overlay needs Kubernetes 1.30 or later for the admission policy. Applying it needs rights to create
  cluster-wide `ValidatingAdmissionPolicy` and `ValidatingAdmissionPolicyBinding` objects.
- A namespace that nothing else runs in. Anyone who can attach to or exec into pods there can read a runner's
  just-in-time config.
- The controller in dry run, and a verified runner image before any live use ([Going live](going-live.md)).

## Steps

1. **Create the namespace and the controller's identity.** Review, then apply the opt-in example:

   ```sh
   kubectl apply -k deploy/kubernetes-worker
   ```

   It creates `cipool-runners` with Pod Security `restricted`, a pod quota, an ingress-deny NetworkPolicy, and the
   `cipool-pod-launcher` ServiceAccount with a Role limited to pods and `pods/attach`
   ([what it grants](../KUBERNETES.md#kubernetes-namespace-as-a-worker)). The overlay also creates the cluster-wide policy `cipool-runner-pod-policy` and labels `cipool-runners` with `cipool.example.io/runner-namespace=true`; removing that label turns the control off. Keep other Secrets and ServiceAccounts
   out of the namespace. For egress limits, apply `deploy/kubernetes-worker-egress` instead
   ([runner egress](../KUBERNETES.md#runner-egress)).

2. **Give the controller a credential.** From outside the cluster, write an owner-only kubeconfig for
   `cipool-pod-launcher` with a short-lived token, and rotate it before it expires:

   ```sh
   kubectl create token cipool-pod-launcher -n cipool-runners --duration=24h
   ```

   A controller in the same cluster can use `in_cluster = true` instead, at the cost of giving its pod an API
   credential ([details](../KUBERNETES.md#kubernetes-namespace-as-a-worker)). Create the `cipool-controller`
   ServiceAccount in your controller overlay, and bind it by adding `components: [components/in-cluster]` (paths are relative to your overlay; from a sibling of `deploy/kubernetes-worker`, use `../kubernetes-worker/components/in-cluster`, as `deploy/kubernetes-worker-egress` does) to your
   worker overlay. The controller pod itself must run as that ServiceAccount: set `serviceAccountName: cipool-controller` and `automountServiceAccountToken: true` on it in your controller overlay, because the base workload sets automount to false, and do not use `default` (see [KUBERNETES.md](../KUBERNETES.md#kubernetes-namespace-as-a-worker)). With the Tailscale component, bind `cipool-tailscale` instead; see the details for the trade-off.

3. **Declare the worker** in the controller config and restart the controller:

   ```toml
   [kubernetes_workers.cluster-a]
   kubeconfig = "/etc/cipool/kubeconfig-runners"   # absolute path; or in_cluster = true
   namespace = "cipool-runners"                     # default and kube-* are refused
   slots = 2                                        # 1-32
   class = "opportunistic"                          # or always_on
   ```

   Optional keys are `context`, `arch`, `requests`, `limits`, `scratch_medium` and
   `priority_class` ([runners that yield to other workloads](../KUBERNETES.md#runner-priority)). An invalid table stops the
   controller at start. Slots, class and arch come from this table, not the dashboard.

4. **Check and enable.** The worker arrives switched off. On **Workers**, run **Check connection**; it reports
   `ready` when `kubectl auth can-i` allows both pod creation and `pods/attach`. Then enable it.

## Verify

- **Check connection** reports `ready`.
- **Workers** shows the worker's backend as Kubernetes with its namespace, and that headroom is not measured.
- In dry run, a queued pool job shows "Would start a runner" with this worker on **Queue**.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Check reports `worker_access` | RBAC refuses pod creation or attach. Check the RoleBinding subject, and add `get` on `pods/attach` on clusters older than 1.31. |
| Check reports `unreachable` | The API server did not answer. Check the kubeconfig path, context and network path from the controller. |
| The controller refuses to start after a config change | `kubeconfig`, `in_cluster`, `context` or `namespace` changed while the worker has runners. Drain it and wait, or use a new worker name. |
| Jobs cannot resolve `github.com` with the egress component | Your cluster DNS uses other labels or NodeLocal DNSCache. Change the DNS rule first. |
| A pod is evicted mid-job | With `scratch_medium = "disk"`, a write past `sizeLimit` evicts the pod. Raise `tmpfs_size`. |
| Another workload cannot start while runners fill the node | Runner pods have the same priority as other pods by default. Set `priority_class` ([runner priority](../KUBERNETES.md#runner-priority)). An evicted runner's job fails. |
| A credential may have leaked | Use the **dedicated runner namespace recovery** in [KUBERNETES.md](../KUBERNETES.md#kubernetes-namespace-as-a-worker). This recovery deletes `cipool-runners` and restores the worker into a namespace with a new name, because a pod create already past admission could land in a namespace recreated under the old name, and it checks that no pods remain under the old name; use it only after confirming that namespace contains no controller, Tailscale component, or unrelated workloads. The controller and any shared `cipool` namespace identities have separate recovery steps. The previous request-timeout wait and repeated empty-pod listings are historical context, not a verified recovery gate. This recovery has not been verified on a cluster. |
