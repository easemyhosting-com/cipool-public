# Guides

One page per task. Each guide says who it is for, what you need first, the steps, how to check the result, and
what to do when something fails. [Onboarding](../ONBOARDING.md) puts the same tasks in first-run order.

Every guide starts with a **Verified on** note that says how far that path has been tested:

- **Simulated tests**: unit or end-to-end tests with fake GitHub, workers or clusters.
- **Checked against code**: the commands and files were read or rendered against the current code, without
  running the path.
- **Verified with real services in dry run**: run against real GitHub accounts and real machines, with the
  controller in dry run, so no runner started and no variable was written.
- **Never run**: written from the code and the design only.

| Guide | For | Verified on |
|---|---|---|
| [Controller on Docker Compose](controller-docker-compose.md) | A long-running controller on one Docker host | Real services, dry run |
| [Controller on Kubernetes or K3s](controller-kubernetes.md) | Running the controller in a cluster | Checked against code |
| [Tailscale setup](tailscale.md) | Reaching workers over a tailnet | Real services, dry run (Compose sidecar); Kubernetes sidecar rendered only |
| [GitHub App and billing](github-app-and-billing.md) | Connecting personal accounts and organizations | Real services, dry run (personal); simulated (organizations) |
| [Add a Linux worker](linux-worker.md) | Lending a Linux machine to the pool | Real services, dry run (default mode); live jobs on real hosts (rootless); bootstrap run on one |
| [Outbound worker without SSH](../OUTBOUND_WORKERS.md) | Lending a computer the controller cannot reach | Stand-in jobs in local Docker |
| [Add a macOS worker](macos-worker.md) | Lending a Mac to the pool | Checked against code |
| [Kubernetes namespace as a worker](kubernetes-namespace-worker.md) | Running jobs as pods in a cluster | Throwaway local cluster; never a real job |
| [Going live](going-live.md) | The owner-approved canary | Never run |
| [Roll back or drain a worker](rollback-and-drain.md) | Stopping pooling, taking a worker offline | Simulated tests |
