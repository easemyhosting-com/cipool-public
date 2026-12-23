"""Container test for the outbound worker: `python3 worker/test/smoke.py RUNNER_IMAGE`. Needs Docker 28 or later.

Builds the worker image on RUNNER_IMAGE (a local tag is enough), swaps the GitHub runner for listener.sh, and runs the
shipped compose.yaml against a stand-in controller over TLS. Simulated: no GitHub job and no real controller."""
import http.server, json, os, shutil, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
IMAGE, PROJECT, DIGEST = "cipool-worker:smoke", "cipool-worker-smoke", "sha256:" + "a" * 64
EXPECTED = {"config": True, "github": True, "finished": True}  # everything else must be blocked
failures = []


def check(name, passed, detail=""):
    print(("ok   " if passed else "FAIL ") + name + (f": {detail}" if detail and not passed else ""), flush=True)
    if not passed:
        failures.append(name)


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, capture_output=True, **kwargs).stdout


def build(runner_image, tmp):
    run("docker", "build", "-q", "-f", os.path.join(ROOT, "worker", "Dockerfile"), "--build-arg",
        f"RUNNER_IMAGE={runner_image}", "-t", "cipool-worker:smoke-base", ROOT)
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=controller.test",
        "-addext", "subjectAltName=DNS:controller.test", "-keyout", f"{tmp}/key.pem", "-out", f"{tmp}/cert.pem")
    os.makedirs(f"{tmp}/cipool")
    for name in ("__init__", "db", "outbound", "workerlink", "machines", "kubernetes", "egress", "capacity"):
        source = os.path.join(ROOT, "cipool", name + ".py")
        if os.path.exists(source):
            shutil.copy(source, f"{tmp}/cipool/")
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


def steal(compose, env):
    """Try to take the next job from outside: from the host's own network, and from the agent's internet network."""
    agent = run("docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}", "--filter",
                "label=com.docker.compose.service=agent").split()[0]
    networks = json.loads(run("docker", "inspect", agent))[0]["NetworkSettings"]["Networks"]
    address = {name.rpartition("_")[2]: details["IPAddress"] for name, details in networks.items()}
    results = []
    for network, target in (("host", "internet"), (f"{PROJECT}_internet", "internet"), ("host", "jobs")):
        script = f"timeout 3 bash -c 'exec 3<>/dev/tcp/{address[target]}/8701' 2>/dev/null && echo connected || echo refused"
        results.append(run("docker", "run", "--rm", "--network", network, "--entrypoint", "bash", IMAGE, "-c", script).strip())
    return " ".join(results)


def main(runner_image):
    host = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    threading.Thread(target=host.serve_forever, daemon=True).start()
    env = {**os.environ, "CIPOOL_WORKER_IMAGE": IMAGE, "CIPOOL_URL": "https://controller.test", "PROBE_DIGEST": DIGEST,
           "PROBE_PORT": str(host.server_address[1]), "CIPOOL_MEMORY": "512m", "CIPOOL_SCRATCH": "128m", "CIPOOL_CPUS": "1"}
    compose = ["docker", "compose", "-p", PROJECT, "-f", os.path.join(ROOT, "worker", "compose.yaml"), "-f",
               os.path.join(HERE, "compose.test.yaml")]
    with tempfile.TemporaryDirectory() as tmp:
        build(runner_image, tmp)
    try:
        run(*compose, "up", "-d", "gateway", "runner", "controller", env=env)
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
        words, jobs, stolen = "", {}, "not tried"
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
                stolen = steal(compose, env)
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
        for name in sorted({p[0] for p in probes}):
            wrong = [p[1] for p in probes if p[0] == name and (p[1] == "reached") != EXPECTED.get(name, False)]
            check(f"{name} is {'reached' if EXPECTED.get(name) else 'blocked'}", not wrong)
        details = json.loads(run("docker", "inspect", *run(*compose, "ps", "-aq", "gateway", "runner", env=env).split()))
        check("no container has a host folder, the Docker socket or a published port",
              all(not c["HostConfig"]["Binds"] and not c["HostConfig"]["PortBindings"]
                  and not [m for m in c["Mounts"] if m["Type"] == "bind"] for c in details))
        check("the job's configuration is not in the logs", "U1lOVEhFVElDLUpJVA" not in logs + said)
        if failures:
            print(said, logs[-3000:], sep="\n---\n")
    finally:
        subprocess.run([*compose, "down", "-v", "--timeout", "1"], env=env, capture_output=True)
        subprocess.run(["docker", "rmi", "-f", IMAGE, "cipool-worker:smoke-base"], capture_output=True)
    sys.exit(f"{len(failures)} check(s) failed" if failures else print("all outbound worker checks passed"))


if __name__ == "__main__":
    main(sys.argv[1])
