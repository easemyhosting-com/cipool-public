/** Static guidance for each connector. Text describes current controller behavior only. */
export const CONNECTOR_HELP: Record<string, { what: string; how: string; cli?: string }> = {
  github_app: {
    what: "One shared GitHub App. Each account owner installs it on the private repositories they choose.",
    how: "Create the App, enable Device Flow in its settings, then send the install link to each account owner.",
    cli: "cipool app status",
  },
  billing: {
    what: "A read-only sign-in per account. It lets the router see how many hosted Actions minutes are used. It cannot change billing, plans or payment.",
    how: "Start it here. The account owner enters the code on GitHub while signed in as that account. GitHub only exposes usage to a user token, so the App's installation token can't do this.",
    cli: "cipool auth check",
  },
  token_fallback: {
    what: "A gh login or a fine-grained token file, used for an account when no App token is available.",
    how: "Store a token in ~/.config/cipool/tokens/OWNER. A token file overrides the App for that account.",
    cli: "cipool auth status",
  },
  ssh_workers: {
    what: "Machines that run pool jobs in one-job, non-root containers. Their slots are shared by every account.",
    how: "Add the worker from Get started, check SSH and container runtime access, then enable it with a slot limit.",
    cli: "cipool machine NAME --enable --slots 4",
  },
  tailscale: {
    what: "Lists peers visible to a controller that is already connected to a tailnet.",
    how: "Open Workers for host sign-in or sidecar setup. Refresh inventory after connecting.",
    cli: "cipool discover",
  },
  runner_image: {
    what: "The container image each runner starts from. Live mode refuses to start without it.",
    how: "Set a digest-pinned, non-root image whose entrypoint reads its JIT payload from stdin in config.toml.",
  },
  ntfy: {
    what: "Push alerts for stuck jobs, machines going down, and unreadable usage.",
    how: "Set ntfy_url in config.toml. Alerts always appear in the dashboard as well.",
  },
  prometheus: {
    what: "Low-cardinality request counts and latency on a separate metrics listener.",
    how: "Set CIPOOL_METRICS_PORT (and optionally CIPOOL_METRICS_BIND) before starting the controller.",
  },
  otlp: {
    what: "Request spans sent to an OpenTelemetry collector. Headers, query strings and bodies are excluded.",
    how: "Set OTEL_EXPORTER_OTLP_ENDPOINT or OTEL_EXPORTER_OTLP_TRACES_ENDPOINT before starting the controller.",
  },
  fleethub: {
    what: "Reports fresh host memory readings to existing FleetHub resources. CIPool runs without it.",
    how: "Map machines under [fleethub.machines] in config.toml, preview with the CLI, then publish with --apply.",
    cli: "cipool fleethub",
  },
  kubernetes_arc: {
    what: "A read-only view of Kubernetes ARC scale sets next to the Docker pool.",
    how: "Planned. ARC capacity stays managed separately.",
  },
};

/** One-line card copy, shown in the grid. */
export const CONNECTOR_CARD: Record<string, string> = {
  github_app: "One shared App. Each account owner installs it on chosen private repos.",
  billing: "Read-only access to hosted-minute usage. Needed for routing.",
  token_fallback: "Use a gh login or a fine-grained token file instead of the App.",
  ssh_workers: "Register a host by address. SSH and container runtime access are checked first.",
  tailscale: "Discover peers from a tailnet this controller is already on.",
  runner_image: "Digest-pinned, non-root image that reads its JIT payload from stdin.",
  ntfy: "Push stuck-job, machine-down and usage alerts to a topic.",
  prometheus: "Request counts and latency on a separate metrics listener.",
  otlp: "Send request spans to a collector. Headers and bodies are excluded.",
  fleethub: "Report host memory readings to an existing FleetHub resource",
  kubernetes_arc: "Read-only view of ARC scale sets next to the Docker pool",
};
