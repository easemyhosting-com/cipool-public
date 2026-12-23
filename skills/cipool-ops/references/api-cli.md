# API and CLI operations

Use the target revision's [API contract](../../../docs/UI_ARCHITECTURE.md#api-contract-v1), [command reference](../../../docs/REFERENCE.md#command-reference), and [HTTP handler](../../../cipool/server.py) for payload validation. Use the `/api/v1` routes.

## Read existing state

Use a controller loopback URL or authorized tunnel. A tunnel that forwards different local and remote ports can require the controller's own Host value. Keep the same origin for writes. Remote access uses the configured HTTPS origin and its authenticated proxy. `X-CiPool: 1` is a request guard, not an access credential.

```sh
origin=http://127.0.0.1:8787
curl -fsS --max-time 10 -o /dev/null -w 'health HTTP %{http_code}\n' "$origin/healthz"
curl -fsS --max-time 10 "$origin/api/v1/state" |
  python3 -c 'import json, sys; state=json.load(sys.stdin); print("live:", state["live"], "App configured:", state["auth"]["configured"])'
```

| Read | Use |
|---|---|
| `/healthz` | Controller and loop health. A fresh fixture can report 503 until its loops are ready. |
| `/api/v1/state` | Mode, queue and latest dispatch plan, workers and runner state, repo flags, alerts and usage. |
| `/api/v1/onboarding`, `/api/v1/integrations` | Checklist, App and connector status. Billing setup may include an active device code. |
| `/api/v1/recommendations?days=30` | Read-only recommendations from the ledger. |
| `/api/v1/worker-bootstrap?os=linux` | Render a script for operator review. Which host and key it uses comes from the target controller. |

Keep checks focused on the fields needed for the task. For authorization HTTP statuses, use `cipool auth check` in the target controller's environment. A healthy controller or a configured App does not prove usable billing.

## Send an authorized operation

Write requests use a JSON object (16 KiB maximum), a matching Host and Origin, and `X-CiPool: 1`. Send only the fields requested. Re-read the target row or result after success. Handle 400 validation, 403 origin or header failures, 409 conflicts or an active preview, and 503 during shutdown. If a request times out, inspect current state before retrying.

Example for an authorized worker drain in an isolated dry-run fixture:

```sh
curl -fsS --max-time 10 "$origin/api/v1/machine" \
  -H "Origin: $origin" -H 'X-CiPool: 1' -H 'Content-Type: application/json' \
  --data '{"name":"fixture-worker","enabled":false}'
```

| POST action | Request and effect |
|---|---|
| `machine` | `name` plus requested settings such as `slots`, `class`, `allowed` or `enabled`. First enable checks readiness. A disabled worker can retain active runners while draining. |
| `add-worker`, `check-machine` | Registration takes `name`, `host`, `user`, `slots`, `class`; connection check takes `name`. Registration persists disabled state. A connection check can probe SSH, Docker or Kubernetes and record the result. |
| `repo`, `owner` | Use `full_name` or `login` respectively with the documented settings. Repo admission requires restored GitHub access and explicit workflow attestation after review. |
| `queue-rule` | `scope` (`owner`, `repo`, `branch`, `job`), `target` (login, `owner/repo` or numeric job ID), `branch` for a branch, and either boolean `prioritized` or `mode` (`any`, `prefer`, `only`) with `machine`. Choices other than a job's stay until undone. |
| `priority`, `alert-resolve` | Use numeric `id` and boolean `prioritized` for priority. Use numeric `id` for alert resolution. |
| `discover`, `router` | Send `{}`. Discovery runs asynchronously. Routing preview reads GitHub and may update local records. It sends no variable writes and rejects overlapping previews. The dispatch plan in `state.plan` is a separate view of job placement. |
| `mode` | Takes `{"live":false}` or `{"live":true}`. The live transition requires the approved canary and runner configuration. |
| `github-app`, `github-billing` | Start browser flows through the UI. They need GitHub account confirmation and a callback or Device Flow. The callback GET can save credentials. |

The handoff's local real-data preview proxies a limited set of operations. A rejected write there is a reason to use the intended authenticated dashboard or authorized controller interface.

## Use the CLI where it owns the operation

Run `cipool --help` and `cipool COMMAND --help` in the target environment. Use `status`, `machines`, `repos`, `queue`, `health`, `decisions`, and `recommend` for inspection. Use `cipool router` without `--apply` for a routing preview. Use `cipool machine NAME --container-engine docker|podman` to select an engine once the worker is disabled and its active runners have left. Follow the documented CLI and deployment procedures for workflow attestation, health-setting edits, stuck-runner recovery, worker bootstrap, and Kubernetes RBAC. For rollback or live acceptance, read `docs/guides/rollback-and-drain.md` or `docs/guides/going-live.md` first.
