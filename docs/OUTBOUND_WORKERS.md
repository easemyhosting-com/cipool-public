# Outbound workers

Use a computer as a worker when the controller cannot connect to it: no SSH, no Tailscale, no open port. The worker makes
outbound HTTPS calls to the controller and runs one job at a time in a container. It suits a laptop you lend to the pool
for a few hours.

SSH and Kubernetes workers are unchanged. The feature is off until you set `url`.

**Status: it cannot run your jobs yet.** You can connect, approve and revoke a worker, but [live mode](REFERENCE.md#live-mode-and-startup)
refuses this worker type until it has its own readiness checks, and dry run starts no jobs. Keep it disabled on a controller you use: an
enabled one keeps every worker out of live mode. Everything on this page has been tested with a
stand-in controller and stand-in jobs in local Docker, not with a real GitHub job. The worker image is not published yet, so you build it
yourself.

## Before you lend a computer

- **You need the permission of whoever owns or manages it.** A job runs your repository's code on that computer and network. An
  employer's laptop usually has rules about this.
- **Whoever controls that computer can see everything the job sees:** the repository's code, and any secret the job uses. The
  containers protect the computer from the job, not the job from the computer. On a friend's laptop, choose only repositories you
  would let that friend read, whose jobs use no important secrets.
- **Run trusted workflows only,** as with every worker.

## Set up the controller

This guide covers a controller that runs as a host service. The worker API listens on loopback, and the shipped Docker Compose and Kubernetes
files do not publish its port yet. On Kubernetes, a proxy in the controller's own pod can reach it.

1. Add this to `config.toml` and restart the controller:

    ```toml
    [outbound_workers]
    url = "https://cipool.example.com"   # the address workers use; https only
    port = 8789                          # loopback port of the worker API
    session_hours = 8                    # 1-24; each start needs a new code
    ```

2. Send `/worker/v1/` on that address to port 8789, **past** your sign-in proxy. These calls carry the worker's signature, not a
   browser login. Send everything else to the sign-in proxy as before. For example, in nginx, in front of the sign-in proxy:

    ```nginx
    # In the http block:
    # One limit for each IPv4 address or IPv6 /64, since one IPv6 user can have a whole /64. The (?!...) part keeps
    # IPv4 clients of an IPv6 listener apart.
    map $binary_remote_addr $worker_client {
      default $binary_remote_addr;
      "~(?s)^(?!\x00{10}\xff\xff)(?<worker_net>.{8}).{8}$" $worker_net;
    }
    limit_req_zone $worker_client zone=worker_api:1m rate=5r/s;
    limit_conn_zone $worker_client zone=worker_api_open:1m;

    # In the server block:
    location /worker/v1/ {
      proxy_pass http://127.0.0.1:8789;
      proxy_read_timeout 60s;            # the worker waits up to 25 seconds for a job
      client_max_body_size 8k;
      proxy_request_buffering on;        # nginx's default: a slow sender waits here, not at the controller
      limit_req zone=worker_api burst=20;
      limit_conn worker_api_open 8;      # raise it for more than 8 workers behind one address
    }
    ```

   Behind a CDN, nginx sees the CDN's address, so strangers and your worker would share one limit. For Cloudflare, add
   `real_ip_header CF-Connecting-IP;` and a `set_real_ip_from` line for each of [Cloudflare's address ranges](https://www.cloudflare.com/ips/).
   Do not point a tunnel straight at port 8789: the limits above belong in front of it.

   Never send any other path to port 8789, and never let `/api/` or `/workers/` skip the sign-in.

The controller creates its own key in `outbound-workers.key` beside its database. Back it up with the database. If it is lost,
every outbound worker must be connected again.

## Set up the worker

The computer needs Docker Engine 28 or later, and Docker Compose. With Docker Desktop, first remove every folder under
**Settings > Resources > File sharing**.

1. Build the worker image from a checkout, on the runner image your controller uses (`[runner] image`):

    ```sh
    docker build -f worker/Dockerfile --build-arg RUNNER_IMAGE=ghcr.io/OWNER/REPOSITORY-runner@sha256:DIGEST -t cipool-worker:local .
    ```

2. Copy `worker/compose.yaml` and `worker/cipool-worker` into a folder, and create `.env` beside them:

    ```sh
    CIPOOL_URL=https://cipool.example.com
    CIPOOL_WORKER_IMAGE=cipool-worker:local
    ```

    Optional settings: `CIPOOL_CPUS` (2), `CIPOOL_MEMORY` (4g), `CIPOOL_SCRATCH` (2g for each writable folder, counted in the
    memory), and `CIPOOL_ALLOW` for [more hosts](#what-a-job-can-reach).

## Connect it the first time

1. On the dashboard's **Workers** page, choose to connect a computer without SSH. Name it and pick its repositories. You get a link
   that works once, for 10 minutes.
2. On the computer, run `./cipool-worker` and paste the link.
3. The worker shows a page address and four words. Open the page and sign in. **Approve only if it shows the same four words.**
4. The page shows a code. Type it into the worker within 5 minutes. After 5 wrong tries the request is cancelled. If the worker then
   says the request expired although the page accepted the code, its answer was lost: remove the worker on the Workers page and
   start again with a new link.
5. The worker is registered but disabled. **Leave it disabled for now.** While it is enabled, the controller cannot enter live mode for any
   worker, because this worker type has no readiness checks yet.

Without the dashboard, use `cipool outbound invite NAME --repo OWNER/REPO`, `pending`, `approve REQUEST` and `revoke NAME`.

## Every later start

Run `./cipool-worker`, open the page it shows, compare the words, approve, and type the new code. The session lasts
`session_hours`. A short network failure does not need a new code; a restart does. When the time is up no new job starts, and a running
one gets up to one more hour before both sides end it. Press Ctrl-C to stop at once, which ends a running job. If you
stop during a job and start again, the new start reports that job over, and the worker can take the next one. This also
holds after a power cut. GitHub may list the lost job as running for a while longer.

**Revoke connection** on the Workers page stops new jobs and new sessions at once and tells the worker to end its job, which it does
within about 25 seconds when it is connected. A worker that does not obey loses its slot after 15 minutes. What a computer you no
longer trust does with a job it already has cannot be undone, so also cancel that run on GitHub.

**To use a revoked worker again,** or after the controller's key was lost: remove the worker on the Workers page, stop
`./cipool-worker` on the computer if it still runs, run `docker volume rm cipool-worker_state` there to delete its old key, and
connect it with a new link.

## What a job can reach

| Destination | Reachable |
| --- | --- |
| GitHub, its package and artifact hosts, npm, PyPI and nodejs.org, on port 443 | Yes, through the worker's gateway |
| Hosts you add in `CIPOOL_ALLOW`, such as `registry.example.com` or `.example.com` | Yes, if every address is public |
| Any other site, plain HTTP, SSH, DNS for public names | No |
| The computer itself, its network, other containers, the controller | No, unless you add the controller's name to `CIPOOL_ALLOW` |
| The Docker socket, any folder of the computer, the worker's key | No |

The other way round, programs on the computer cannot ask the agent for a job: it listens only on the network it shares with the runner.

The gateway also checks that a job's TLS handshake names the site it asked for, because one CDN address serves many sites. It cannot see
inside the encrypted connection, so an allowed CDN that routes by what is inside could still pass a request on.

Tools that ignore the `HTTPS_PROXY` setting cannot connect at all. There is no `docker build`, `services:` or `container:`, as on
every CIPool worker.

The agent and gateway containers can use the network normally. Only the runner container, where jobs run, is closed in. Each job gets
a fresh container life: its root is read-only and its writable folders are in memory and start empty.

**The limit of a container.** A flaw in Docker or the Linux kernel could let a job out of its container. Docker Desktop and Colima run
containers in a virtual machine, so the job would be in that machine, which sees any folder shared with it. That is why file sharing must
be off. Docker Engine directly on Linux has no virtual machine in between: the job would be on the computer itself. Do not use a computer
like that if it holds anything a job must not see.

## What the worker sends

| Message | Contents |
| --- | --- |
| First start | The link's ID and a proof that the worker has the link's secret, then as for Start |
| Start | Public keys, processor type, worker version, runner image digest |
| Code | Request ID and the code you typed |
| Ask for work | Session ID, busy or free, and the number of this request |
| Job received | Session and lease ID |
| Job ended, or cut off by the last stop | Session and lease ID, and the job's [CPU and memory line](DOCKER.md#measured-use) |

The controller refuses a message with any other field. The worker never sends the computer's name, users, files, processes, local
addresses or job logs. The controller and any proxy in front of it see its public IP address.

The controller can answer only: start this one runner, stop it, or the session has ended. No message carries a command, image, path
or setting.

## How the connection is protected

| Check | Stops |
| --- | --- |
| Only the signed-in owner can create a link. It works once, for 10 minutes | Strangers asking to join |
| The link carries the controller's public key. Its secret is proven, not sent | A false controller, or a stolen address |
| Four words worked out from the keys each side sees | Someone replacing a key on the way |
| A code shown only after sign-in and typed at the computer | Approving somebody else's device by mistake |
| Every request is signed by the worker and every reply by the controller, tied to that request | Changed, forged or repeated messages. There is no token to steal |
| Session keys are made at each start and kept in memory | A copy of the stored key joining an open session |
| A new approval and code at each start | A copy of the stored key being enough |
| The runner configuration is encrypted for that session and sent once | A proxy that ends TLS, such as a CDN, reading it |

Requests that do not verify all get the same "not found" answer. The controller raises an alert when a second copy asks to connect while
one is connected (`outbound-second-start`) and when codes run out (`outbound-code`). If you did not start the second copy, decline it
and revoke the worker.

A proxy that ends TLS for your **dashboard** can act as you there, so it is trusted in any setup. The worker's key is a file in a Docker
volume: someone who controls the computer can use it during a session you approved.

## When the connection drops

- After 90 seconds of silence the worker is offline and gets no new job.
- A worker that cannot reach the controller for 10 minutes, sleep included, ends its job itself.
- After 15 minutes the controller treats the job as over and frees the slot. The same applies to a worker that was told to stop and only
  keeps saying it is busy.
- A job that was sent but not confirmed is never sent again; GitHub's job stays queued for another runner.

## Check it yourself

`python3 worker/test/smoke.py RUNNER_IMAGE` runs the shipped containers with a stand-in controller over TLS. A stand-in job tries to reach
the computer, the network, the internet, a second job, the runner's connection to the agent and files from the job before it. It also tries to
take a job from outside the containers, and to ignore a stop. It takes about 45 seconds.
