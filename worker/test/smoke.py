"""Container test for the outbound worker: `python3 worker/test/smoke.py RUNNER_IMAGE`. Needs Docker 28 or later.

Builds the worker image on RUNNER_IMAGE (a local tag is enough), swaps the GitHub runner for listener.sh, and runs the
shipped compose.yaml against a stand-in controller over TLS. Simulated: no GitHub job and no real controller."""
import http.server, json, os, shutil, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
IMAGE, PROJECT, DIGEST = "cipool-worker:smoke", "cipool-worker-smoke", "sha256:" + "a" * 64
# What each ordinary job must report (listener.sh), and whether it may get through.
EXPECTED = {**dict.fromkeys(("config", "github", "own-server", "finished"), True), **dict.fromkeys((
    "other-site", "other-site-by-handshake", "internet-direct", "host-direct", "host-by-gateway", "lan-by-gateway", "plain-http",
    "controller-by-gateway", "public-dns", "second-job", "runner-connection", "supervisor", "docker-socket", "worker-key", "root-write", "left-over"), False)}
failures = []


def check(name, passed, detail=""):
    print(("ok   " if passed else "FAIL ") + name + (f": {detail}" if detail and not passed else ""), flush=True)
    if not passed:
        failures.append(name)


def run(*args, **kwargs):
    try:
        return subprocess.run(args, check=True, text=True, capture_output=True, **kwargs).stdout
    except subprocess.CalledProcessError as error:
        print(error.stderr, file=sys.stderr)
        raise


def build(runner_image, tmp):
    run("docker", "build", "-q", "-f", os.path.join(ROOT, "worker", "Dockerfile"), "--build-arg",
        f"RUNNER_IMAGE={runner_image}", "-t", "cipool-worker:smoke-base", ROOT)
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=controller.test",
        "-addext", "subjectAltName=DNS:controller.test", "-keyout", f"{tmp}/key.pem", "-out", f"{tmp}/cert.pem")
    os.makedirs(f"{tmp}/cipool")
    # Package the controller's Python modules together so transitive imports stay in sync.
    for name in os.listdir(os.path.join(ROOT, "cipool")):
        if name.endswith(".py"):
            shutil.copy(os.path.join(ROOT, "cipool", name), f"{tmp}/cipool/")
    for name in ("listener.sh", "controller.py"):
        shutil.copy(os.path.join(HERE, name), tmp)
    with open(f"{tmp}/Dockerfile", "w", encoding="utf-8") as file:
        file.write(f"""FROM cipool-worker:smoke-base
ENV CIPOOL_RUNNER_IMAGE=test/runner@{DIGEST}
COPY --chmod=0755 listener.sh /home/runner/bin/Runner.Listener
COPY --chmod=0644 cert.pem /etc/cipool-test-ca.pem
COPY controller.py cert.pem key.pem /srv/
COPY cipool /srv/cipool
""")
    run("docker", "build", "-q", "-t", IMAGE, tmp)


def steal():
    """Try to take the next job from outside: from the host's own network, and from the agent's internet network. Also
    returns how every container of the project was started, read while the agent runs."""
    containers = json.loads(run("docker", "inspect", *run("docker", "ps", "-q", "--filter",
                                                          f"label=com.docker.compose.project={PROJECT}").split()))
    agent = next(c for c in containers if c["Config"]["Labels"]["com.docker.compose.service"] == "agent")
    networks = agent["NetworkSettings"]["Networks"]
    address = {name.rpartition("_")[2]: details["IPAddress"] for name, details in networks.items()}
    results = []
    for network, target in (("host", "internet"), (f"{PROJECT}_internet", "internet"), ("host", "jobs")):
        script = f"timeout 3 bash -c 'exec 3<>/dev/tcp/{address[target]}/8701' 2>/dev/null && echo connected || echo refused"
        results.append(run("docker", "run", "--rm", "--network", network, "--entrypoint", "bash", IMAGE, "-c", script).strip())
    return " ".join(results), containers


class Host(http.server.BaseHTTPRequestHandler):
    """A service on this computer that a job must not reach."""

    def do_GET(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


def main(runner_image):
    # A Docker VM on macOS reaches the loopback address. On Linux a container reaches only the other addresses.
    host = http.server.HTTPServer(("127.0.0.1" if sys.platform == "darwin" else "0.0.0.0", 0), Host)
    threading.Thread(target=host.serve_forever, daemon=True).start()
    env = {**os.environ, "CIPOOL_WORKER_IMAGE": IMAGE, "CIPOOL_URL": "https://controller.test", "PROBE_DIGEST": DIGEST,
           "PROBE_PORT": str(host.server_address[1]), "CIPOOL_MEMORY": "512m", "CIPOOL_SCRATCH": "128m", "CIPOOL_CPUS": "1"}
    compose = ["docker", "compose", "-p", PROJECT, "-f", os.path.join(ROOT, "worker", "compose.yaml"), "-f",
               os.path.join(HERE, "compose.test.yaml")]
    with tempfile.TemporaryDirectory() as tmp:
        build(runner_image, tmp)
    try:
        run(*compose, "up", "-d", "gateway", "runner", "controller", env=env)
        control = subprocess.run(["docker", "run", "--rm", "--add-host", "host.docker.internal:host-gateway", "--entrypoint", "curl",
                                  IMAGE, "-sS", "-m", "5", f"http://host.docker.internal:{host.server_address[1]}/"], capture_output=True)
        check("an ordinary container does reach this computer, so the blocked results mean something", control.returncode == 0,
              control.stderr.decode())
        events = subprocess.Popen([*compose, "logs", "-f", "--no-log-prefix", "controller"], env=env, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        worker = subprocess.Popen([*compose, "run", "--rm", "-T", "--no-deps", "--use-aliases", "agent"], env=env, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        stop = threading.Timer(80, lambda: (events.kill(), worker.kill()))
        stop.start()

        def early_exit():
            worker.wait()
            time.sleep(3)  # enough to read the last events of a run that went well
            events.kill()
        threading.Thread(target=early_exit, daemon=True).start()
        words, jobs, stolen, containers = "", {}, "not tried", []
        for line in events.stdout:
            if not line.startswith("{"):
                print("  controller:", line.rstrip())
                continue
            event = json.loads(line)
            if event["kind"] in ("link", "code"):
                words = event.get("words", words)
                try:
                    worker.stdin.write(event[event["kind"]] + "\n")
                    worker.stdin.flush()
                except BrokenPipeError:
                    break
            elif event["kind"] == "steal":
                stolen, containers = steal()
            elif event["kind"] == "job":
                jobs[event["name"]] = event
            elif event["kind"] == "finished":
                break
        said, _ = worker.communicate(timeout=30)
        stop.cancel()
        events.kill()
        events.wait()
        events.stdout.close()
        check("both sides show the same words", bool(words) and words in said, said)
        for name in ("cipool-first", "cipool-second"):
            usage = jobs.get(name, {}).get("usage")
            check(f"{name} ran and reported its use", bool(usage) and usage[0].startswith("cipool-usage v=1 memory_peak="), str(jobs))
        check("another program on this computer cannot reach the agent", stolen == "refused refused refused", stolen)
        check("a job that ignores the stop is ended anyway", 15 < jobs.get("cipool-stubborn", {}).get("seconds", 99) < 40, str(jobs))
        check("the session ends when the worker is revoked", worker.returncode == 0 and "session has ended" in said, said)
        logs = run(*compose, "logs", "--no-log-prefix", "runner", env=env)
        probes = [line.split()[1:] for line in logs.splitlines() if line.startswith("probe: ")]
        check("both ordinary jobs tried to get out", sum(p == ["config", "reached"] for p in probes) == 2, logs)
        check("no unknown probes", {p[0] for p in probes} == set(EXPECTED), str({p[0] for p in probes} ^ set(EXPECTED)))
        for name, expected in EXPECTED.items():
            wanted = "reached" if expected else "blocked"
            seen = [p[1] for p in probes if p[0] == name]
            check(f"{name} is {wanted}", seen == [wanted, wanted], str(seen))
        details = [c for c in containers if c["Config"]["Labels"]["com.docker.compose.service"] in ("agent", "gateway", "runner")]
        check("no container has a host folder, the Docker socket or a published port",
              sorted(c["Config"]["Labels"]["com.docker.compose.service"] for c in details) == ["agent", "gateway", "runner"]
              and all(not [b for b in c["HostConfig"]["Binds"] or [] if b.startswith("/")] and not c["HostConfig"]["PortBindings"]
                      and not [m for m in c["Mounts"] if m["Type"] == "bind"] for c in details), str(len(details)))
        check("the job's configuration is not in the logs", "U1lOVEhFVElDLUpJVA" not in logs + said)
        if failures:
            print(said, logs[-3000:], sep="\n---\n")
    finally:
        subprocess.run([*compose, "down", "-v", "--timeout", "1"], env=env, capture_output=True)
        subprocess.run(["docker", "rmi", "-f", IMAGE, "cipool-worker:smoke-base"], capture_output=True)
    sys.exit(f"{len(failures)} check(s) failed" if failures else print("all outbound worker checks passed"))


if __name__ == "__main__":
    main(sys.argv[1])
