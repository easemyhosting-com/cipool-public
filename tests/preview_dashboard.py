"""Serve an offline dashboard fixture from a disposable SQLite file."""
import argparse
import json
import signal
import sys
import tempfile
import time
from pathlib import Path

from test_cipool import add_machine, add_repo, make_engine, queue_job
from test_access_paths import InvitationGitHub, RECIPIENT, WRITE
from test_outbound import URL, Worker
from cipool import capacity, kubernetes, outbound, telemetry, usage, workerlink
from cipool.db import DB
from cipool.router import HOSTED, fleet_value
from cipool.server import DashboardServer, make_handler

# Test-only: resets the simulated collaborator invitations so a retried Playwright test starts clean. The route exists
# only in this synthetic preview server, never in the controller's own handler (cipool.server).
INVITATION_RESET = "/__fixture__/collaborator-invitations/reset"
# Test-only, like the reset above: a simulated outbound worker that asks to connect, then types the code it is given.
OUTBOUND_JOIN, OUTBOUND_CODE = "/__fixture__/outbound/join", "/__fixture__/outbound/code"


def preview_server(fixture, port, invitations):
    base = make_handler(fixture)
    lent = []

    def outbound_fixture(path, data):
        link = fixture.outbound
        if path == OUTBOUND_JOIN:
            fixture.db.x("DELETE FROM machines WHERE name='lent-mac'")
            link.forget("lent-mac")
            lent[:] = [Worker(link)]
            lent[0].join(link.invite("lent-mac", ["alice/api"])["link"])
            return {"request": lent[0].request, "words": link.pending()[0]["words"]}
        return {"connected": "session" in lent[0].code(data["code"])}

    class PreviewHandler(base):
        def do_POST(self):
            if self.path in (OUTBOUND_JOIN, OUTBOUND_CODE) and fixture.outbound and self._local_request():
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                return self._send(200, json.dumps(outbound_fixture(self.path, data)))
            if self.path != INVITATION_RESET:
                return super().do_POST()
            if invitations is None or not self._local_request() or self.headers.get("X-CiPool") != "1":
                return self._send(404, '{"error":"not found"}')
            invitations.reset()
            return self._send(200, '{"ok":true}')

    telemetry.configure()
    return DashboardServer(("127.0.0.1", port), PreviewHandler)


def seed(e, g, large):
    db = e.db
    now = e.now()
    db.x("INSERT INTO owners(login,token_ok,enabled,fail_count) VALUES('carol',0,0,2)")
    # Snapshot savings are calculated from this month's jobs.
    for job_id, owner, repo, source, minutes in (
        (1, "alice", "alice/api", "exact", 312),
        (2, "bob", "bob/worker", "estimated", 96),
    ):
        db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at)
                VALUES(?,?,1,?,?,'pool',?,?)""", (job_id, job_id, owner, repo, minutes, now))
        db.x("UPDATE owners SET usage_source=?,ledger_synced_at=? WHERE login=?", (source, now, owner))
    db.x("UPDATE owners SET usage_mode='estimate' WHERE login='bob'")
    db.x("""UPDATE owners SET used=1820,remaining=180,reserve=200,
             last_target='fleet',checked_at=? WHERE login='alice'""", (now - 240,))
    db.x("""UPDATE owners SET used=410,remaining=1590,reserve=200,
             last_target='hosted',checked_at=? WHERE login='bob'""", (now - 240,))
    hosts = [
        ("ci-host", 4, 1, 1, 8, 3.2, 16, 9),
        ("build-node", 2, 1, 1, 4, 0.7, 8, 4),
        ("laptop", 1, 1, 0, 8, 0.2, 16, 12),
        ("spare", 0, 0, 1, 4, 0.3, 8, 1),
        ("builder", 2, 1, 1, 4, 2.1, 8, 3),
    ]
    if large:
        hosts += [(f"host-{i}", 6, 1, 1, 8, 1.4, 16, 10) for i in range(6, 9)]
        hosts = [(name, 6, enabled, online, cores, load, total, free)
                 for name, slots, enabled, online, cores, load, total, free in hosts]
    for name, slots, enabled, online, cores, load, total, free in hosts:
        add_machine(db, name, slots, online=online, enabled=enabled)
        fresh = now - 10 if online else now - 900
        db.x("""UPDATE machines SET last_seen=?,probe_checked_at=?,capacity_checked_at=?,
                 cpu_cores=?,cpu_load=?,ram_total_mib=?,ram_available_mib=? WHERE name=?""",
             (fresh, fresh, fresh, cores, load, total * 1024, free * 1024, name))
    # One Kubernetes worker: the cluster schedules pods, so it reports no headroom.
    e.kubernetes_workers = kubernetes.validate_workers({"cluster": {"in_cluster": True, "namespace": "ci-runners", "slots": 2}})
    kubernetes.sync_workers(db, e.kubernetes_workers)
    db.x("UPDATE machines SET enabled=1,online=1,last_seen=?,probe_checked_at=? WHERE name='cluster'", (now - 10, now - 10))
    db.x("UPDATE machines SET backoff_until=?, detail='Docker probe failed' WHERE name='builder'", (now + 180,))
    db.x("UPDATE machines SET docker_mode='rootless' WHERE name IN ('ci-host','laptop')")
    db.x("UPDATE machines SET docker_mode='rootful' WHERE name='build-node'")
    db.x("UPDATE machines SET kind='manual', ssh_user='cipool', os='linux' WHERE name='builder'")
    db.x("UPDATE machines SET allowed='alice', os='macos', arch='arm64' WHERE name='laptop'")
    repos = [("alice/api", 9), ("alice/web", 5), ("bob/worker", 6), ("bob/docs", 3)]
    if large:
        for login in ("dev-a", "dev-b"):
            db.x("INSERT INTO owners(login,token_ok) VALUES(?,1)", (login,))
        repos += [(f"{'dev-a' if i % 2 else 'dev-b'}/repository-{i}", i % 10) for i in range(36)]
    for repo, priority in repos:
        add_repo(db, repo, prio=priority)
        db.x("UPDATE repos SET ci_runner=? WHERE full_name=?",
             (fleet_value() if repo.startswith("alice/") else HOSTED, repo))
    db.x("UPDATE repos SET enabled=0,archived=1 WHERE full_name='bob/docs'")
    active_repos = [repo for repo, _ in repos if repo != "bob/docs"]
    for i in range(60 if large else 7):
        repo = active_repos[i % len(active_repos)]
        queue_job(g, repo, 1000 + i, created=now - (12 - i % 12) * 60)
        g.jobs_[1000 + i][0].update(name=("Release", "Browser suite", "Unit tests")[i % 3],
                                   html_url=f"https://github.com/{repo}/actions/runs/{1000 + i}")
        # alice/web gives each job its own label (see maint.EXACT_CONTRACT). Every repository has a PR branch and main.
        if repo == "alice/web":
            g.jobs_[1000 + i][0]["labels"].append(f"cipool-job-{1000 + i}-test-0")
        number = 40 + active_repos.index(repo)
        g.runs_[repo][-1].update({"head_branch": "main"} if i // len(active_repos) % 2 else {
            "head_branch": f"feature/{repo.split('/')[1]}-update",
            "pull_requests": [{"number": number, "base": {"repo": {"url": f"https://api.github.com/repos/{repo}"}}}]})
    e.collect()
    for i, (repo, job) in enumerate((("alice/api", "Integration tests"), ("alice/web", "Build")), 1):
        runner = f"cipool-fixture-{i}"
        db.x("""INSERT INTO runners(name,machine,repo,state,spawned_at,seen_at)
                 VALUES(?,'ci-host',?,'busy',?,?)""", (runner, repo, now - 45, now))
        db.x("""INSERT INTO jobs(id,repo,workflow,head_branch,job_name,status,runner_name,labels,created_at,started_at)
                 VALUES(?,?,'CI','main',?,'in_progress',?,'["self-hosted","fleet"]',?,?)""",
             (i, repo, job, runner, now - 120, now - 40))
    db.x("""INSERT INTO decisions(ts,owner,repo,target,reason,applied)
             VALUES(?,'alice','alice/api','fleet','Allowance reached the reserve',1)""", (now - 210,))
    db.raise_alert("machine-down", "builder", "builder is backing off after a Docker probe failed.")
    # Activity and Settings: a router preview, finished jobs for timings, heartbeats and a worker override.
    db.x("""INSERT INTO decisions(ts,owner,repo,target,reason,applied)
             VALUES(?,'bob','bob/worker','hosted','Allowance above reserve plus hysteresis',0)""", (now - 90,))
    for i, (repo, job, conclusion, pool) in enumerate((("alice/api", "Unit tests", "success", True),
                                                        ("alice/web", "Build", "failure", True),
                                                        ("bob/worker", "Lint", "success", False)), 100):
        labels = '["self-hosted","fleet"]' if pool else '["ubuntu-latest"]'
        db.x("""INSERT INTO jobs(id,repo,job_name,status,conclusion,labels,created_at,started_at,completed_at,html_url)
                 VALUES(?,?,?,'completed',?,?,?,?,?,?)""",
             (i, repo, job, conclusion, labels, now - 1500 + i, now - 1440 + i, now - 900 + i,
              f"https://github.com/{repo}/actions/runs/{i}"))
    for name in ("ci-host", "build-node", "laptop"):
        db.x("INSERT INTO machine_heartbeats(machine,ts,ok,load1,ram_available_mib,detail) VALUES(?,?,1,0.5,4096,'')",
             (name, now - 20))
    db.x("""UPDATE machines SET health_override='{"stale_heartbeat_s": 900}' WHERE name='laptop'""")
    seed_job_history(db, now)
    seed_run_times(db, now)
    e.dispatch()


def seed_job_history(db, now):
    """Named ledger rows this month, one group per recommendation (see cipool.recommend)."""
    start = usage.month_start(now)
    groups = (
        ("alice", "alice/api", "CI", "Unit tests", "linux", (4, 5, 6, 5, 7)),          # pool
        ("alice", "alice/web", "CI", "Browser suite", "linux", (38, 42, 51, 40)),      # keep_hosted: heavy
        ("bob", "bob/worker", "Release", "Build macOS", "macos", (12, 14, 13)),        # keep_hosted: macOS
        ("alice", "alice/api", "CI", "Integration tests", "pool", (9, 11, 10)),        # already_pool
        ("bob", "bob/worker", "CI", "Lint", "linux", (2,)),                            # insufficient_data
    )
    job_id = 5000
    for owner, repo, workflow, job, kind, durations in groups:
        for i, minutes in enumerate(durations, 1):
            job_id += 1
            # Spread over the month so far; on the 1st of a month this still stays inside the window.
            completed = start + (now - start) * i / (len(durations) + 1)
            db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at,workflow,job_name)
                    VALUES(?,?,1,?,?,?,?,?,?,?)""", (job_id, job_id, owner, repo, kind, minutes, completed, workflow, job))


def seed_run_times(db, now):
    """Timed runs of the queued jobs on GitHub and on two workers, from before this month (the Queue shows 90 days)."""
    before = usage.month_start(now) - 86400
    job_id = 7000
    for repo, job, hosted, workers in (
        ("alice/api", "Release", (240, 260, 250), {"ci-host": (330, 350), "build-node": (460,)}),
        ("alice/api", "Integration tests", (400, 420), {"ci-host": (480, 500)}),
        ("alice/web", "Browser suite", (660, 700), {"ci-host": (520, 540), "build-node": (900,)}),
        ("alice/web", "Build", (120,), {"ci-host": (30,)}),
    ):
        for kind, machine, seconds in [("linux", "", s) for s in hosted] + [
                ("pool", name, s) for name, runs in workers.items() for s in runs]:
            job_id += 1
            db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at,workflow,job_name,
                                           timing_runner,run_seconds,queue_seconds) VALUES(?,?,1,?,?,?,?,?,?,?,?,?,20)""",
                 (job_id, job_id, repo.split("/")[0], repo, kind, -(-seconds // 60), before, "CI", job,
                  "self_hosted" if machine else "hosted", seconds))
            if machine:
                runner = f"cipool-timed-{job_id}"
                db.x("INSERT INTO runners(name,machine,repo,state,spawned_at) VALUES(?,?,?,'gone',?)",
                     (runner, machine, repo, before - seconds))
                db.x("""INSERT INTO jobs(id,repo,job_name,status,runner_name,labels,created_at,completed_at)
                        VALUES(?,?,?,'completed',?,'["self-hosted","fleet"]',?,?)""",
                     (job_id, repo, job, runner, before - seconds - 20, before))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=("empty", "fleet", "scale"), default="fleet", nargs="?")
    parser.add_argument("--port", type=int, default=8877)
    args = parser.parse_args()
    # Test runners stop the preview with SIGTERM; exit normally so the throwaway database folder is removed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with tempfile.TemporaryDirectory(prefix="cipool-preview-") as folder:
        fixture, memory, github, _ = make_engine(live=False)
        memory._mem.close()
        fixture.db = DB(str(Path(folder) / "fixture.db"))
        # The engine migrated the in-memory database when it was built; the file database needs the same launch columns.
        fixture._ensure_launch_columns()
        fixture.router.db = fixture.router.ledger.db = fixture.db
        now = time.time()
        fixture.now = fixture.router.now = fixture.router.ledger.now = lambda: now
        fixture.placement_budget = capacity.limits(capacity.DEFAULTS)
        fixture.cfg['runner']['image'] = ''
        fixture.live_blocker = 'Configure a verified runner image to go live.'
        fixture.outbound = outbound.Link(fixture.db, {"outbound_workers": {"url": URL}}, workerlink.SigningKey(), now=fixture.now)
        fixture.outbound._started = 0  # the preview's clock stands still
        invitations = None
        if args.scenario != "empty":
            for login in ("alice", "bob"):
                fixture.db.x("INSERT INTO owners(login,token_ok) VALUES(?,1)", (login,))
            seed(fixture, github, args.scenario == "scale")
            if args.scenario == "fleet":
                invitations = InvitationGitHub(fixture.db, fallback=github)
                invitations.write_responses[WRITE["repo"]] = (422, {})
                fixture.gh.transport = invitations
                fixture.cfg["main_account"] = RECIPIENT
        # Preserve the fixture if Discover is used from the preview.
        fixture.discover = lambda: None
        fixture.connect_tailscale = lambda: {
            "state": "sidecar", "detail": "Configure the sidecar's one-time auth key in the deployment.", "login_url": None,
        }
        for name in ("discover", "tick", "router"):
            fixture.loop_health[name] = {"ok": True, "checked_at": now}
        with preview_server(fixture, args.port, invitations) as server:
            print(f"Synthetic {args.scenario} dashboard on http://127.0.0.1:{server.server_port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
