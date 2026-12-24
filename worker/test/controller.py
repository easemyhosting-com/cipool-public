"""Stand-in controller for worker/test/smoke.py: the real worker API over TLS, one test worker and three test jobs."""
import json, ssl, sys, threading, time

sys.path.insert(0, "/srv")
from cipool import outbound, workerlink as wire  # noqa: E402
from cipool.db import DB  # noqa: E402
from cipool.machines import StopUnconfirmed  # noqa: E402

URL, DIGEST, JIT = "https://controller.test", sys.argv[1], "U1lOVEhFVElDLUpJVA=="


def say(kind, **values):
    print(json.dumps({"kind": kind, **values}), flush=True)


db = DB("/tmp/test.db")
db.x("INSERT INTO repos(full_name,owner,name,private,enabled) VALUES('alice/app','alice','app',1,1)")
link = outbound.Link(db, {"outbound_workers": {"url": URL}}, wire.SigningKey())
server = outbound.WorkerServer(("0.0.0.0", 443), outbound.make_handler(link))
tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
tls.minimum_version = ssl.TLSVersion.TLSv1_2
tls.load_cert_chain("/srv/cert.pem", "/srv/key.pem")
server.socket = tls.wrap_socket(server.socket, server_side=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
time.sleep(1.1)  # messages signed in the second the controller started are refused (Link._fresh)
say("link", link=link.invite("laptop", ["alice/app"])["link"])


def approve():
    while not link.pending():
        time.sleep(0.1)
    request = link.pending()[0]
    say("code", words=request["words"], code=link.approve(request["id"])["code"])
    while not link.session("laptop"):
        time.sleep(0.1)


def job(name, stop=False, config=JIT):
    ended = threading.Event()
    backend = outbound.OutboundBackend(db.one("SELECT * FROM machines"), {
        "image": "test/runner@" + DIGEST, "entrypoint": "/usr/local/bin/cipool-runner", "uid": 1001, "gid": 1001})
    backend.link = link
    started, seen = time.time(), []
    backend.start(name, "alice/app", config, on_output=lambda out: seen.append(out.decode()), on_exit=ended.set,
                  on_failure=lambda code: (seen.append("failed"), ended.set()))
    if stop:
        while db.one("SELECT state FROM outbound_leases WHERE runner=?", (name,))["state"] != "running":
            time.sleep(0.1)
        time.sleep(1)
        try:
            backend.stop(name)
        except StopUnconfirmed:
            pass  # it is being stopped; the lease ends when the worker says so
    ended.wait(60)
    say("job", name=name, seconds=round(time.time() - started, 1), usage=seen)


approve()
job("cipool-first")
job("cipool-second")
say("steal")  # the runner is idle now: the best moment for another program to ask for its job
time.sleep(4)
job("cipool-stubborn", stop=True, config="U1RVQkJPUk4tSklU")
link.revoke("laptop")
say("finished")
time.sleep(60)
