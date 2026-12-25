# Controller on Docker Compose

For the owner who wants a long-running controller on one Docker host, joined to a tailnet through a Tailscale
sidecar. For a quick look without Tailscale, the README's five-minute dry run starts the
[published image](../REFERENCE.md#published-controller-image) with `docker run` instead. The reference for every service and setting is
[Docker Compose deployment](../DOCKER.md).

> **Verified on.** Real services, dry run. The Compose stack, the worker bootstrap and the connection checks ran on
> a real Linux arm64 Docker host with a real Linux x64 worker over a tailnet. No runner has been started through
> this deployment. Running the published image through `compose.image.yaml` is checked against code
> (`docker compose config` resolves it); pulling the published image on a real host is not verified. The health
> check and the watchdog are covered by simulated tests only. For remote access, `oauth2-proxy` refused
> unauthenticated and forged requests on a real deployment; a complete Google sign-in through Tailscale Serve is
> not verified.

## Before you start

- A Docker host with Docker Compose: a Linux server, or a Mac with colima or Docker Desktop for testing.
- A checkout of this repository on that host (the Compose files are in `deploy/docker`).
- A one-time Tailscale auth key ([Tailscale setup](tailscale.md#create-the-auth-key)).
- Build the image on the host itself when its CPU architecture differs from your workstation's, or use the
  published image (step 5).

## Steps

1. **Create the private directory** outside the repository. It holds the config, the controller's SSH key, token
   files and the Tailscale key ([layout](../DOCKER.md#private-files)). From the checkout's root:

   ```sh
   umask 077    # owner-only directories and files, including the Tailscale key saved below
   P=~/.config/cipool/docker
   mkdir -p "$P/config" "$P/ssh" "$P/tokens" "$P/tailscale"
   cp deploy/kubernetes/config.example.toml "$P/config/config.toml"
   ssh-keygen -t ed25519 -N '' -C cipool-controller -f "$P/ssh/id_ed25519"
   touch "$P/ssh/known_hosts"
   ```

   Save the Tailscale auth key as `$P/tailscale/ts_authkey` from the same shell. If you created the directory
   earlier without the `umask`, tighten it with `chmod -R go= ~/.config/cipool`.

2. **Write the env file.** Pick a free `CIPOOL_DASHBOARD_PORT` if 8787 is taken:

   ```sh
   cat > ~/.config/cipool/docker.env <<EOF
   CIPOOL_PRIVATE_DIR=$HOME/.config/cipool/docker
   CIPOOL_TS_HOSTNAME=cipool
   # CIPOOL_DASHBOARD_PORT=8787
   EOF
   ```

3. **Seed the private volume and start the stack** from `deploy/docker`:

   ```sh
   cd deploy/docker
   E=~/.config/cipool/docker.env
   tar -C ~/.config/cipool/docker -cf - . | docker compose --env-file $E run --rm -T seed
   docker compose --env-file $E up -d --build
   ```

   Run the seed again after you change a private file, then restart `cipool` if you changed `config.toml`.

4. **Define the CLI helper.** Run every `cipool` command inside the controller container: its database and App
   credentials live in its volumes, so a `cipool` installed on the host would see a different, empty state.

   ```sh
   cip() { docker compose --env-file "$E" exec -T cipool cipool "$@"; }
   ```

5. **Optional: run the published image** instead of building. Add two lines to the env file, then pull and
   start from `deploy/docker` ([details](../DOCKER.md#published-image)). For this repository's image,
   `docker pull ghcr.io/easemyhosting-com/cipool-public:main` prints the current digest:

   ```sh
   COMPOSE_FILE=compose.yaml:compose.image.yaml
   CIPOOL_IMAGE=ghcr.io/OWNER/REPOSITORY@sha256:DIGEST
   ```

   ```sh
   docker compose --env-file $E pull cipool
   docker compose --env-file $E up -d
   ```

6. **Open the dashboard.** From a workstation, tunnel with the same port on both ends, because the dashboard
   checks the `Host` header: `ssh -N -L 127.0.0.1:PORT:127.0.0.1:PORT HOST`, then open `http://localhost:PORT/`, where
   `PORT` is the dashboard port you set in `CIPOOL_DASHBOARD_PORT` (default 8787).
   For access from any tailnet device, turn on [remote access](../DOCKER.md#remote-access).

Continue with [GitHub App and billing](github-app-and-billing.md) and then [add a worker](linux-worker.md).

## Verify

`PORT` is the dashboard port you set in `CIPOOL_DASHBOARD_PORT` (default 8787).

```sh
curl -s http://127.0.0.1:8787/healthz     # on the host: {"ok": true, ...}
docker compose --env-file $E ps           # cipool shows (healthy) after its start period
cip status                                # "mode: dry run" and "tailscale: connected"
```

Use the port your controller listens on if you changed it.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Network fails to start with "Pool overlaps" | The default bridge range is taken. Set `CIPOOL_BRIDGE_SUBNET` to a free range in the env file. |
| The page on the dashboard port is something else | Another process already holds that port, which can fail without an error. Pick another `CIPOOL_DASHBOARD_PORT`. |
| Files from your home folder appear empty on a Mac | colima and Docker Desktop VMs only see some host paths. Seed the volume, as above, instead of bind-mounting. |
| Image build fails with `apt-get` exit 100 | The Debian mirror timed out. Retry the build. |
| Compose refuses to start and names `CIPOOL_IMAGE` | `compose.image.yaml` is in `COMPOSE_FILE` but the digest is missing. Add `CIPOOL_IMAGE` or remove the override. |
| `cip status` says Tailscale is logged out | The auth key was used, expired or not seeded. See [Tailscale setup](tailscale.md#troubleshooting). |
| `cip auth status` says "token file refused" | Other users can read a file in `tokens/`. Make it owner-only (`chmod 600`) and seed again. |
| `docker compose ps` shows unhealthy | A service loop failed or stopped reporting. Docker does not restart it for that; the controller's watchdog exits on a hung loop and `restart: unless-stopped` brings it back ([health and restart](../DOCKER.md#health-and-restart)). Check `docker compose --env-file $E logs cipool`. |
