"""The outbound worker's agent: connects to one controller, asks for work, and hands each job to the runner container.

It holds the worker's key. It cannot start containers and has no access to Docker or to files on the host."""
import http.client, json, os, platform, re, signal, socket, sys, threading, time, urllib.error, urllib.request

try:
    import workerlink as wire
except ImportError:  # in the repository's tests
    from cipool import workerlink as wire

VERSION = "1"
STATE = "/state/worker.json"
# The job this worker was last given. A start that was cut off leaves it behind, and the next one reports that job over.
LAST_JOB = "/state/job.json"
RUNNER_PORT = 8701
CALL_S = wire.POLL_S + 20  # for one whole call, however slowly the answer arrives
MAX_SLOW_CALLS = 8  # calls given up on whose threads have not ended yet
QUIET_S = 1  # after a runner container ends, before the next one is taken
STOP_S = 60  # the runner container ends its job within 20 seconds of a stop
USAGE = re.compile(rb"cipool-usage [ -~]{1,480}")


class NoAnswer(Exception):
    """The controller could not be reached, or something other than it answered."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Controller:
    """Signed calls to one address. Every reply must carry the signature of the controller named in the setup link."""

    def __init__(self, url, public):
        self.url, self.public = wire.controller_url(url), public
        self._slow = []
        self._open = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open

    def call(self, key, op, message):
        """One call, bounded as a whole: the timeout of a socket covers only one read, and this worker's own limits on a
        job must be checked however slowly a proxy passes the answer on."""
        self._slow = [thread for thread in self._slow if thread.is_alive()]
        if len(self._slow) >= MAX_SLOW_CALLS:
            time.sleep(1)
            raise NoAnswer("too many slow calls")
        result, began = [], time.time()

        def run():
            try:
                result.append(self._call(key, op, message))
            except NoAnswer as error:
                result.append(error)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(CALL_S)
        if not result:
            self._slow.append(thread)
            raise NoAnswer("too slow")
        # The wait above does not count time asleep on Linux. An answer from before a long sleep is out of date: the
        # controller may have given the job up meanwhile.
        if time.time() - began > CALL_S:
            raise NoAnswer("too late")
        if isinstance(result[0], NoAnswer):
            raise result[0]
        return result[0]

    def _call(self, key, op, message):
        limit = time.monotonic() + CALL_S
        body = json.dumps(message).encode()
        headers = wire.sign_request(key, op, body, time.time())
        # Some proxies refuse Python's default User-Agent.
        request = urllib.request.Request(self.url + wire.PREFIX + op, data=body, method="POST", headers={
            **headers, "Content-Type": "application/json", "User-Agent": "cipool-worker"})
        try:
            with self._open(request, timeout=wire.POLL_S + 15) as answer:
                reply, signature = b"", answer.headers.get("Cipool-Signature")
                while part := answer.read1(65536):
                    reply += part
                    if len(reply) > 4 * wire.MAX_BODY or time.monotonic() > limit:
                        raise ValueError("too long or too slow")
            wire.check_reply(self.public, op, headers["Cipool-Nonce"], reply, signature)
            return json.loads(reply)
        except (OSError, ValueError, http.client.HTTPException, wire.Refused) as error:
            raise NoAnswer(type(error).__name__) from None


def jobs_address():
    """This container's address on the network it shares with the runner alone.

    The agent also has a network that this computer's other programs can reach. Listening there would let any of them
    ask for a job. So an answer that leads out through that network is not used: a name server outside may answer for
    "runner" before its container has started."""
    def address_towards(host):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((host, RUNNER_PORT))  # sends nothing; picks the route
            return probe.getsockname()[0]
    while True:
        try:
            found = address_towards(socket.gethostbyname("runner"))
            if found != address_towards("192.0.2.1"):  # any outside address: the way out of this container
                return found
        except OSError:
            pass
        time.sleep(1)


class Runner:
    """The runner container's connection. One connection is one container life and gets at most one job."""

    def __init__(self, address):
        self._lock = threading.Lock()
        self._connection, self._given, self._last = None, False, b""
        self._quiet = 0  # a connection made before this time may be from the container that has just ended
        self._server = socket.create_server(address, backlog=4)
        self.address = self._server.getsockname()
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def ready(self):
        with self._lock:
            return self._connection is not None and not self._given

    @property
    def working(self):
        with self._lock:
            return self._connection is not None and self._given

    def _accept(self):
        while True:
            try:
                connection, _ = self._server.accept()
            except OSError:  # for example too many open files: without this thread the worker would get no job again
                time.sleep(1)
                continue
            made = time.monotonic()
            with self._lock:
                taken = self._connection is not None or made < self._quiet
                if not taken:
                    self._connection, self._given = connection, False
            if taken:
                connection.close()  # a job asking for another job; a new runner container tries again
                continue
            threading.Thread(target=self._read, args=(connection,), daemon=True).start()

    def _read(self, connection):
        kept = b""
        try:
            while data := connection.recv(4096):
                kept = (kept + data)[-1024:]
        except OSError:
            pass
        found = USAGE.findall(kept)
        with self._lock:
            self._last = found[-1] if found and self._given else b""
            self._quiet = time.monotonic() + QUIET_S
            self._connection = None
        connection.close()

    def give(self, configuration):
        with self._lock:
            if self._connection is None or self._given:
                return False
            self._given, self._last = True, b""
            try:
                self._connection.sendall(configuration + b"\n")
            except OSError:
                pass  # the reader sees the connection end
            return True

    def stop(self):
        """End the job, if there is one. An idle runner would take this line for a job."""
        with self._lock:
            if self._connection is not None and self._given:
                try:
                    self._connection.sendall(b"stop\n")
                except OSError:
                    pass

    def usage(self):
        with self._lock:
            return self._last.decode("ascii")


def load(path):
    try:
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return None


def save(path, state):
    temporary = path + ".new"
    with os.fdopen(os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w", encoding="utf-8") as file:
        json.dump(state, file)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, path)
    folder = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)  # a power cut must not undo the rename
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def describe(session_key, box_key):
    """Everything the controller is told about this machine."""
    image = os.environ.get("CIPOOL_RUNNER_IMAGE", "").rpartition("@")[2]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise SystemExit("Build the worker image on a runner image pinned by digest, like ghcr.io/OWNER/REPOSITORY-runner@sha256:DIGEST.")
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine())
    return {"session_key": session_key.public, "box_key": box_key.public, "arch": arch, "version": VERSION, "image": image}


def connect(url, path=STATE, ask=input, say=print):
    """First setup or a later start, up to an open session. Returns (controller, session key, box key, session, seconds)."""
    state = load(path)
    session_key, box_key = wire.SigningKey(), wire.BoxKey()  # new for every start, and never written to disk
    start = describe(session_key, box_key)
    if state is None:
        say("This worker is not connected yet. On your controller open Workers, choose Add worker, then Connect a "
            "computer without SSH, and copy the link.")
        try:
            invite, secret, public = wire.read_invitation(ask("Paste the link: "), url)
        except wire.Refused:
            raise SystemExit(f"That is not a connection link for {url}. Copy the whole link.") from None
        key, controller = wire.SigningKey(), Controller(url, public)
        proof = wire.join_proof(secret, key.public, session_key.public, box_key.public)
        op, message = "join", {"invite": invite, "proof": proof, "key": key.public, "start": start}
    else:
        if state["url"] != url:
            raise SystemExit(f"This worker belongs to {state['url']}. To connect it to another one, run "
                             "`docker volume rm cipool-worker_state` first.")
        key, public = wire.SigningKey(wire.unb64(state["key"], 32)), state["controller"]
        controller = Controller(url, public)
        op, message = "hello", {"key": key.public, "start": start}
    try:
        answer = controller.call(key, op, message)
    except NoAnswer:
        raise SystemExit("No valid answer from the controller. Check this computer's connection and clock first. "
                         "Otherwise the link has expired or been used, or this worker was revoked: then remove it on the "
                         "dashboard, run `docker volume rm cipool-worker_state` here, and connect it with a new link.") from None
    say(f"\nOpen this page and sign in:\n  {answer['approve']}\n\nApprove only if it shows these words:\n  "
        f"{wire.check_words(public, key.public, session_key.public, answer['request'])}\n")
    while True:
        try:
            result = controller.call(key, "code", {"request": answer["request"], "code": ask("Code from that page: ")})
        except NoAnswer:
            # At the first start the controller may have taken the code and only its answer was lost.
            raise SystemExit("The request expired or was declined. Start again." + (
                " If the new link is refused because the name exists, remove that worker on the dashboard first."
                if state is None else "")) from None
        if "session" in result:
            break
        if result.get("error") == "wrong" and not result.get("left"):
            raise SystemExit("Too many wrong codes. Start again.")
        say({"waiting": "Not approved yet. Approve it on that page first.",
             "format": "A code has 8 letters and digits, like 7KQ4-MW9R."}.get(result.get("error"), "Wrong code."))
    if state is None:
        save(path, {"url": url, "controller": public, "key": wire.b64(key.seed), "name": result["name"]})
    say(f"Connected as {result['name']} for up to {result['expires_in'] // 3600} hours. Press Ctrl-C to stop.")
    return controller, session_key, box_key, result["session"], result["expires_in"]


def work(controller, key, box_key, session, seconds, runner, say=print, clock=time.time, sleep=time.sleep, last_job=LAST_JOB):
    """Ask for jobs until the session ends. Returns the reason."""
    lease, heard, wait, polls = None, clock(), 1, 0
    # The start script removed the containers of any earlier start, so the job they ran is over. Saying so frees the slot
    # at once; without it the controller waits until it can be sure.
    earlier = load(last_job)
    # The controller ends the session. This is the worker's own limit, whatever the controller says.
    last = clock() + seconds + wire.FINISH_S
    asked = None  # when the job was first told to stop

    def stop():
        nonlocal asked
        runner.stop()
        asked = clock() if asked is None else asked
    while True:
        if clock() > last:
            runner.stop()
            return "expired"
        if lease and not runner.working:
            say("Job ended.")
            try:
                controller.call(key, "done", {"session": session, "lease": lease, "usage": runner.usage()})
                save(last_job, {})
            except NoAnswer:
                pass  # the next poll says the runner is free, which ends the job there too
            lease = asked = None
        if lease and asked is not None and clock() - asked > STOP_S:
            return "stuck"  # the start script then removes the containers
        # Wall time, so time asleep counts: past this the controller may give the job up, so end it here first.
        if lease and clock() - heard > wire.WORKER_GIVE_UP_S:
            if asked is None:
                say("The controller has been out of reach for too long. Ending the job.")
            stop()
        try:
            if earlier:
                controller.call(key, "done", {"session": session, "lease": earlier["lease"], "usage": ""})
                save(last_job, {})
                earlier = None
            polls += 1
            answer = controller.call(key, "poll", {"session": session, "busy": not runner.ready, "seq": polls})
            heard, wait = clock(), 1
        except NoAnswer:
            sleep(wait)
            wait = min(wait * 2, 30)
            continue
        if "end" in answer:
            runner.stop()
            return answer["end"]
        if "stop" in answer:
            if answer["stop"] == lease:
                stop()
            sleep(1)
        elif "start" in answer and lease is None:
            try:
                configuration = box_key.open(answer["box"], session, answer["start"])
                save(last_job, {"lease": answer["start"]})  # before it can run
                if controller.call(key, "got", {"session": session, "lease": answer["start"]}).get("run") is True:
                    if runner.give(configuration):
                        say("Job started.")
                        lease = answer["start"]
            except (NoAnswer, wire.Refused):
                pass  # never run: the controller withdraws it


def leave(*_):
    raise KeyboardInterrupt


def main():
    # The first process of a container ignores these unless it handles them, and would outlive its closed terminal.
    for name in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(name, leave)
    url = wire.controller_url(os.environ.get("CIPOOL_URL", ""))
    runner = Runner((jobs_address(), RUNNER_PORT))
    reason = work(*connect(url), runner)
    print({"expired": "This session has ended. Start the worker again for a new code.",
           "replaced": "This worker was started somewhere else.",
           "stuck": "The job did not stop. Removing its container."}.get(reason, "The session has ended."))


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
    except ValueError as error:
        sys.exit(f"CIPOOL_URL: {error}")
