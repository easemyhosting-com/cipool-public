# Controller on Kubernetes or K3s

For the owner who already runs a cluster and wants the controller there instead of on a Docker host. The
controller runs as one replica with SQLite on a persistent volume, and the dashboard is reached through
`kubectl port-forward`. The reference is [Run cipool on K3s](../KUBERNETES.md).

> **Verified on.** Checked against code. CI renders `deploy/kubernetes`, `deploy/kubernetes-tailscale` and
> `deploy/kubernetes-worker-egress` with `kubectl kustomize`, and `tests/test_deploy_files.py` checks the rendered
> objects. These docs record no run of the current controller manifests on a real cluster. The opt-in Tailscale
> sidecar has never been applied to a cluster.

## Before you start

- A cluster with a default storage class, such as K3s with its local-path provisioner. Kubernetes 1.29 or later
  if you want the Tailscale sidecar.
- `kubectl` with access to the cluster, and a checkout of this repository.
- The controller image available to the cluster: build the root `Dockerfile` and import it (for example
  `k3d image import cipool:local -c CLUSTER`), or set your registry image by digest in a Kustomize overlay.
- Network reachability from the pod to your workers. For tailnet-only workers, add the
  [Tailscale sidecar](tailscale.md#kubernetes-sidecar).

## Steps

1. **Apply the base and wait for it:**

   ```sh
   kubectl apply -k deploy/kubernetes
   kubectl -n cipool rollout status deployment/cipool
   ```

   For tailnet workers, apply your overlay with the Tailscale component instead, or
   `kubectl apply -k deploy/kubernetes-tailscale`.

2. **Give it the SSH key and verified host keys** for Docker workers, as the `cipool-ssh` Secret with the keys
   `id_ed25519` and `known_hosts`; add an optional `config` key for persistent OpenSSH aliases, ports and proxy
   settings. Token files, if you use them, go in the optional `cipool-tokens` Secret keyed by
   login. Both Secrets are optional mounts, so restart the pod after creating them:

   ```sh
   kubectl -n cipool create secret generic cipool-ssh \
     --from-file=id_ed25519=PATH_TO_KEY --from-file=known_hosts=PATH_TO_KNOWN_HOSTS \
     --dry-run=client -o yaml | kubectl apply -f -
   kubectl -n cipool rollout restart deployment/cipool
   ```

   For custom aliases, ports or proxies, add `--from-file=config=PATH_TO_SSH_CONFIG` to the Secret command.
   Omit it when you do not use custom SSH settings.

   Keep the Secret's `defaultMode: 0440` and `fsGroup` equal to `runAsGroup` (both 10001 in `workload.yaml`).
   The `config` file is optional. CIPool's container SSH config reads it from the mounted Secret; the separate
   `/home/cipool/.ssh` volume remains for connection sockets. CIPool refuses token files that other users can
   read and accepts this root-owned, group-only shape only for its own primary group
   ([details](../KUBERNETES.md#deploy-the-control-plane)). Workers can also be declared under
   `[ssh_hosts]` in a private ConfigMap overlay; the example is `deploy/kubernetes/config.example.toml`.

3. **Open the dashboard** through a port-forward on loopback. Use local port 8787, because the dashboard checks
   the `Host` header:

   ```sh
   kubectl -n cipool port-forward deployment/cipool 8787:8787
   ```

   Then open `http://127.0.0.1:8787`. No Service or Ingress is needed. Never expose the dashboard with a
   `LoadBalancer` or `NodePort` Service or an Ingress. Behind an authenticating HTTPS proxy, set
   `CIPOOL_DASHBOARD_URL` ([details](../KUBERNETES.md#deploy-the-control-plane)).

4. **Run the CLI in the pod:** `kubectl -n cipool exec deployment/cipool -- cipool status`. From here, follow
   [First-time onboarding on K3s](../KUBERNETES.md#first-time-onboarding-on-k3s) or the
   [GitHub App guide](github-app-and-billing.md); the dashboard flow is the same as on Compose.

## Verify

```sh
kubectl -n cipool get pods                                  # one cipool pod, Running
kubectl -n cipool exec deployment/cipool -- cipool status   # "mode: dry run"
```

With the sidecar, also run
`kubectl -n cipool exec deployment/cipool -c cipool -- tailscale --socket /var/run/tailscale/tailscaled.sock status`.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| The pod stays `Pending` | No default storage class for the `cipool-state` claim. Install one or set a class in your overlay. |
| `ErrImagePull` for `cipool:local` | The placeholder image is not in the cluster. Import it, or set your registry image by digest in an overlay. |
| The dashboard rejects the request | The local port is not 8787, or the forward is not on loopback. Use `8787:8787`. |
| `cipool auth status` says "token file refused" | The token Secret's mode or group lets other users read it. Keep `defaultMode: 0440` and `fsGroup` equal to `runAsGroup`. |
| Discovery lists no tailnet peers | The base manifests have no Tailscale. Add the sidecar component, or declare workers under `[ssh_hosts]`. |
| State is lost after a node change | K3s local-path volumes stay on one node. Keep one replica and back up the volume before migrating. |
