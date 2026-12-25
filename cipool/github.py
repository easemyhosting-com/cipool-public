"""GitHub connector. Tokens are never logged or stored in the database.

Token lookup order per owner (first hit wins):
  1. env  CIPOOL_TOKEN_<OWNER>   (owner upper-cased, non-alphanumerics -> _)
  2. file $CIPOOL_TOKEN_DIR/<owner>   (default ~/.config/cipool/tokens/<owner>, mode 600 or 400;
     a file other users can read is refused and the owner gets no token, see token_file_problem)
  3. `gh auth token --user <owner>`  (never `gh auth switch`)
Accounts are discovered from `gh auth status` plus the token directory.
"""
import contextlib, functools, hashlib, http.client, io, json, os, re, socket, stat, subprocess, threading, time
import urllib.request, urllib.error, urllib.parse
from pathlib import Path

API = "https://api.github.com"
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


_MAX_GH_RUNNER_WORKERS = 4  # concurrent custom `gh auth token` runner calls bounded by a deadline
_gh_runner_slots = threading.BoundedSemaphore(_MAX_GH_RUNNER_WORKERS)


def _env_key(owner):
    return "CIPOOL_TOKEN_" + re.sub(r"[^A-Za-z0-9]", "_", owner).upper()


def token_dir():
    return os.environ.get("CIPOOL_TOKEN_DIR") or os.path.join(os.path.expanduser("~"), ".config", "cipool", "tokens")


def token_file_problem(st, euid=None, egid=None):
    """Why a token file must not be used, or None. Mirrors OpenSSH's private-key check.

    Allowed: a regular file owned by this user with no group or other permission bits, or a
    root-owned file readable only by this process's own group (a Kubernetes secret volume with
    `fsGroup` and mode 0440). Anything other users could read or replace is refused.
    """
    euid = os.geteuid() if euid is None else euid
    egid = os.getegid() if egid is None else egid
    mode = stat.S_IMODE(st.st_mode)
    if not stat.S_ISREG(st.st_mode):
        return "not a regular file"
    if mode & 0o007:
        return f"mode {mode:04o} is accessible to other users; use chmod 600"
    if mode & 0o020:
        return f"mode {mode:04o} is group-writable; use chmod 600"
    if st.st_uid == euid:
        if mode & 0o070:
            return f"mode {mode:04o} is group-readable; use chmod 600"
        return None
    if st.st_uid == 0 and st.st_gid == egid and euid != 0:
        return None
    return "owned by another user"


class TokenProvider:
    """Resolves a token per owner and purpose.

    purpose "repo": variables, runs, runners, JIT registration (installation token preferred)
    purpose "plan": a personal account's billing usage (needs its own user token: App user token preferred;
                     gh remains an explicit user-scoped read fallback).
                    Organizations read billing with the "repo" credential instead (GH.org_billing_usage).
    purpose "user": acting as the account itself (gh is allowed)
    A PAT in env/file always wins. `app` is an optional cipool.appauth.AppAuth.
    """

    def __init__(self, runner=None, app=None):
        self._run = runner or self._default_run
        self.app = app
        self.refused = {}  # owner -> reason a token file was refused (no path or token value)

    @staticmethod
    def _default_run(cmd, timeout=20):
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

    def accounts(self):
        names = []
        try:
            r = self._run(["gh", "auth", "status"])
            txt = (r.stdout or "") + (r.stderr or "")
            names += re.findall(r"account (\S+)", txt)
        except Exception:
            pass
        d = token_dir()
        if os.path.isdir(d):
            names += [f for f in os.listdir(d) if not f.startswith(".")]
        for k in os.environ:
            if k.startswith("CIPOOL_TOKEN_") and k not in ("CIPOOL_TOKEN_DIR",):
                names.append(k[len("CIPOOL_TOKEN_"):].lower())
        if self.app:
            names += self.app.known_owners()
        seen, out = set(), []
        for n in names:
            if n.lower() not in seen:
                seen.add(n.lower()); out.append(n)
        return out

    def _pat(self, owner):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner):
            return None
        self.refused.pop(owner, None)  # set again below if the file is still refused
        t = os.environ.get(_env_key(owner))
        if not t:
            folder = Path(token_dir())
            path = folder / owner
            if not os.path.lexists(path) and folder.is_dir():
                matches = [item for item in folder.iterdir() if item.name.casefold() == owner.casefold()]
                if len(matches) == 1:
                    path = matches[0]
            # Anything present under the owner's name is an override: a directory, FIFO or dangling link
            # is refused rather than skipped, so the owner never silently falls back to another credential.
            if os.path.lexists(path):
                return self._read_token_file(owner, path)
        return t or None

    def _read_token_file(self, owner, path):
        """Read a token file only if its permissions pass; a refused file disables the owner's credential."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
        except OSError as error:
            self.refused[owner] = f"unreadable ({error.strerror})"
            return self.REFUSED
        problem = token_file_problem(os.fstat(fd))  # before fdopen, which raises on a directory
        if problem:
            os.close(fd)
            self.refused[owner] = problem
            return self.REFUSED
        with os.fdopen(fd, encoding="utf-8") as f:
            self.refused.pop(owner, None)
            return f.read().strip() or None

    def _gh(self, owner, deadline=None):
        t = None
        try:
            cmd = ["gh", "auth", "token", "--user", owner]  # never `gh auth switch`
            if deadline is None:
                r = self._run(cmd)
            else:
                remaining = min(20.0, deadline - time.monotonic())
                if remaining <= 0:
                    return None
                if self._run is TokenProvider._default_run:
                    r = self._run(cmd, timeout=remaining)
                else:
                    # Keep custom runners used by embeddings from extending the absolute apply deadline. A runner that
                    # never returns keeps its slot, so abandoned calls cannot accumulate threads without bound.
                    if not _gh_runner_slots.acquire(blocking=False):
                        return None
                    finished, result = threading.Event(), []

                    def run():
                        try:
                            result.append(self._run(cmd))
                        except Exception as error:
                            result.append(error)
                        finally:
                            _gh_runner_slots.release()
                            finished.set()

                    try:
                        threading.Thread(target=run, name="cipool-gh-token", daemon=True).start()
                    except Exception:
                        _gh_runner_slots.release()
                        raise
                    if not finished.wait(remaining):
                        return None
                    r = result[0]
                    if isinstance(r, Exception):
                        raise r
            if r.returncode == 0:
                t = (r.stdout or "").strip() or None
        except Exception:
            t = None
        return t

    REFUSED = object()

    def resolve(self, owner, purpose="repo", *, deadline=None):
        """Return (kind, token) with kind in pat|app|gh|refused|none. Tokens are never logged.

        A token file is an explicit override. When its permissions are refused the owner gets no
        credential at all instead of silently falling back to the App or a `gh` login.
        """
        t = self._pat(owner)
        if t is self.REFUSED:
            return "refused", None
        if t:
            return "pat", t
        if purpose == "user":
            t = self._gh(owner, deadline=deadline)
            if t:
                return "gh", t
        app_configured = bool(self.app and self.app.configured())
        # App settings saved but unreadable right now (for example during key rotation) are not a reason to fall back
        # to a personal login for installation-scoped repository work.
        if purpose == "repo" and not app_configured and self.app and self.app.present():
            return "app-unavailable", None
        if app_configured:
            if purpose in ("plan", "user"):
                t = self.app.user_token(owner)
            elif deadline is None:
                t = self.app.installation_token(owner)
            else:
                t = self.app.installation_token(owner, deadline=deadline)
            if t:
                return "app", t
            # Account-scoped reads and actions intentionally retain their
            # gh identity path. All installation-scoped controller operations must stay
            # within the configured App identity, including reads used for routing decisions.
            if purpose == "repo":
                return "app-unavailable", None
        t = self._gh(owner, deadline=deadline)
        if t:
            return "gh", t
        return "none", None

    def token(self, owner, purpose="repo"):
        return self.resolve(owner, purpose)[1]

    def kind(self, owner, purpose="repo"):
        return self.resolve(owner, purpose)[0]


APP_UNAVAILABLE_REASON = "GitHub App credential unavailable; verify the App installation and permissions"


class GHError(Exception):
    def __init__(self, status, message=""):
        super().__init__(f"HTTP {status} {message}".strip())
        self.status = status


class NotSent(GHError):
    """The request failed before any of it was sent: no credential, or the connection could not be set up."""


class RateLimited(GHError):
    """Raised before sending a request while the credential waits out, or keeps headroom under, a rate limit."""

    def __init__(self, message="rate-limit backoff"):
        super().__init__(429, message)


class WriteRefused(Exception):
    """Raised instead of sending a request whose `before_send` check refused it. Not a GHError: nothing was sent."""


LEDGER_HEADROOM = 0.2  # bulk ledger reads stop while less than this share of the hourly limit remains
REQUEST_TIMEOUT_SECONDS = 30
GATED_SEND_SECONDS = 5  # longest a write's request transmission may hold its send gate


def job_finished(job):
    """GitHub can leave `status` at in_progress on a job that ended; a running job has no conclusion or end time."""
    return job.get("status") == "completed" or bool(job.get("conclusion") and job.get("completed_at"))


def _with_final_status(job):
    return {**job, "status": "completed"} if isinstance(job, dict) and job_finished(job) else job


def write_budget_seconds():
    return REQUEST_TIMEOUT_SECONDS + GATED_SEND_SECONDS


def _number(value, default=0.0):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number == number and abs(number) != float("inf") else default


def _api_url(url):
    """Keep API credentials within the GitHub API's HTTPS origin."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        raise GHError(0, "invalid GitHub API URL") from None
    if parsed.scheme != "https" or parsed.netloc.lower() != "api.github.com":
        raise GHError(0, "invalid GitHub API URL")
    return url


class _ApiRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _api_url(newurl))


_api_opener = urllib.request.build_opener(_ApiRedirect())


def _deadline_left(deadline, cap):
    """Seconds the next network step may take, capped by `cap`. Raises TimeoutError once the deadline passes."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("GitHub request deadline reached")
    return min(cap, remaining)


class _DeadlineReader(io.RawIOBase):
    """Socket reader that bounds every receive by the request's absolute deadline, not only by a per-read timeout.

    A server that sends headers or body a byte at a time cannot keep the request open past the deadline.
    """

    def __init__(self, sock, deadline, cap):
        super().__init__()
        self._sock, self._deadline, self._cap = sock, deadline, cap
        self._raw = sock.makefile("rb", buffering=0)  # holds a reference, so urllib closing the socket waits for us

    def readable(self):
        return True

    def readinto(self, buffer):
        self._sock.settimeout(_deadline_left(self._deadline, self._cap))
        return self._raw.readinto(buffer)

    def close(self):
        if not self.closed:
            self._raw.close()
        super().close()


class _DeadlineSocket:
    def __init__(self, sock, deadline, cap):
        self._sock, self._deadline, self._cap = sock, deadline, cap

    def makefile(self, mode, *args, **kwargs):
        return io.BufferedReader(_DeadlineReader(self._sock, self._deadline, self._cap))


class _DeadlineResponse(http.client.HTTPResponse):
    def __init__(self, sock, *args, deadline, cap, **kwargs):
        super().__init__(_DeadlineSocket(sock, deadline, cap), *args, **kwargs)

    def _read_and_discard_trailer(self):
        # CPython accepts EOF in place of the final blank line. A write response is not complete without it.
        while True:
            line = self.fp.readline(http.client._MAXLINE + 1)
            if len(line) > http.client._MAXLINE:
                raise http.client.LineTooLong("trailer line")
            if line in (b"\r\n", b"\n"):
                return
            if not line:
                raise http.client.IncompleteRead(b"")


_MAX_SETUP_WORKERS = 8
_setup_workers = 0
_setup_workers_lock = threading.Lock()


class _Setup:
    """One connection setup running on a worker thread, which the caller can abandon at its deadline.

    The worker registers each socket before it blocks on it. Abandoning shuts down the registered socket, which wakes a
    blocked connect, proxy read or TLS handshake, and makes the worker close every socket it has or later opens.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._abandoned = False
        self._sock = None  # the socket being set up
        self._ready = None  # the finished socket, until the caller takes it
        self._error = None

    def start(self, establish):
        global _setup_workers
        # Reserve a slot before starting so concurrent setups cannot all time out and exceed the bound.
        with _setup_workers_lock:
            if _setup_workers >= _MAX_SETUP_WORKERS:
                return False
            _setup_workers += 1

        def run():
            try:
                establish(self)
            finally:
                self._release_worker()

        try:
            threading.Thread(target=run, name="cipool-github-connect", daemon=True).start()
        except Exception:
            self._release_worker()
            raise
        return True

    @staticmethod
    def _release_worker():
        global _setup_workers
        with _setup_workers_lock:
            _setup_workers -= 1

    def track(self, sock):
        """Register the socket the next blocking step uses. Closes it and raises once the caller has given up."""
        with self._lock:
            if not self._abandoned:
                self._sock = sock
                return
            sock.close()
        raise TimeoutError("GitHub connection setup abandoned at the request deadline")

    def discard(self, sock):
        with self._lock:
            if self._sock is sock:
                self._sock = None
            sock.close()

    def finish(self, sock):
        with self._lock:
            self._sock = None
            if self._abandoned:
                sock.close()
            else:
                self._ready = sock
            self._done.set()

    def fail(self, error):
        with self._lock:
            if self._sock is not None:
                self._sock.close()
                self._sock = None
            self._error = error
            self._done.set()

    def wait(self, timeout):
        """The ready socket, or None once `timeout` passes (the setup is then abandoned). Re-raises a setup error."""
        self._done.wait(max(0.0, timeout))
        with self._lock:
            if self._ready is not None:
                sock, self._ready = self._ready, None
                return sock
            error = self._error
        if error is not None:
            raise error
        self.abandon()
        return None

    def abandon(self):
        with self._lock:
            self._abandoned = True
            if self._ready is not None:
                self._ready.close()
                self._ready = None
            if self._sock is not None:
                try:  # the worker owns the socket and closes it once its blocked call returns
                    socket.socket.shutdown(self._sock, socket.SHUT_RDWR)
                except OSError:
                    pass


class _DeadlineConnection(http.client.HTTPSConnection):
    """HTTPS connection whose connect, send, response headers and body all end at one absolute deadline.

    The connection (DNS, TCP, proxy tunnel, TLS) is set up on a daemon thread that connect() abandons at the deadline,
    because getaddrinfo, trying several addresses and the TLS handshake are not bounded by one socket timeout. The
    request itself is only ever sent from the caller's thread, after connect() returns.

    A write (`before_send` or `send_gate`) reserves time for both transmission and the full response timeout, so its
    connect waits only until then. Once connected, the final check is taken and the complete request headers and body are
    sent while `send_gate()` is entered (or after `before_send()` allows it); otherwise WriteRefused is raised and
    nothing is sent.
    """

    def __init__(self, host, *, deadline, before_send, cap, send_gate=None, **kwargs):
        super().__init__(host, **kwargs)
        self._deadline, self._before_send, self._send_gate, self._cap = deadline, before_send, send_gate, cap
        self._writes = before_send is not None or send_gate is not None
        self._admitted = False
        self._gated_deadline = None
        self._setup = None
        self.response_class = functools.partial(_DeadlineResponse, deadline=deadline, cap=cap)

    def _time_to_write(self):
        return self._deadline - time.monotonic() >= write_budget_seconds()

    def connect(self):
        limit = self._deadline - (write_budget_seconds() if self._writes else 0)
        if limit - time.monotonic() <= 0:
            if self._writes:
                raise WriteRefused()
            raise TimeoutError("GitHub request deadline reached")
        setup = self._setup = _Setup()
        try:
            try:
                started = setup.start(self._establish)
            except RuntimeError as error:  # no thread could be started; its slot is already released
                raise NotSent(0, "GitHub connection setup could not start; retry") from error
            if not started:
                raise NotSent(0, "GitHub connection setup is busy; retry")
            try:
                sock = setup.wait(limit - time.monotonic())
            except Exception as error:
                # DNS, TCP, proxy or TLS setup failed. The request itself is only sent after connect() returns.
                raise NotSent(0, _transport_failure(error, self._deadline)) from error
        except BaseException:
            # An interrupt (for example Ctrl-C) must stop the worker's connection setup, not leave it running.
            setup.abandon()
            raise
        finally:
            self._setup = None
        if sock is None:  # abandoned: the worker can still finish resolving, but closes whatever it opens
            if self._writes:
                raise WriteRefused()
            raise TimeoutError("GitHub connection setup reached the request deadline")
        self.sock = sock

    def close(self):
        setup, self._setup = self._setup, None
        if setup is not None:
            setup.abandon()
        super().close()

    # --- connection setup, on the worker thread: it never sends the request --------------------------------
    def _establish(self, setup):
        try:
            sock = self._connect_any(self._addresses(), setup)
            if self._tunnel_host:
                setup.track(sock)
                self._open_tunnel(sock)
            setup.track(sock)
            setup.finish(self._secure(sock, setup))
        except BaseException as error:
            setup.fail(error)

    def _addresses(self):
        return socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM)

    def _connect_any(self, addresses, setup):
        error = OSError("GitHub API host has no address")
        for family, kind, proto, _, address in addresses:
            sock = socket.socket(family, kind, proto)
            setup.track(sock)
            try:
                sock.settimeout(_deadline_left(self._deadline, self._cap))
                if self.source_address:
                    sock.bind(self.source_address)
                sock.connect(address)
            except OSError as failure:
                setup.discard(sock)
                error = failure
                continue
            if family in (socket.AF_INET, socket.AF_INET6):
                with contextlib.suppress(OSError):  # headers and body leave together, without Nagle's delay
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return sock
        raise error

    def _open_tunnel(self, sock):
        """CONNECT through the proxy urllib chose from the environment. Sends only the proxy handshake."""
        target = f"{self._tunnel_host}:{self._tunnel_port}"
        headers = dict(self._tunnel_headers)
        if not any(name.lower() == "host" for name in headers):
            headers["Host"] = target
        lines = [f"CONNECT {target} HTTP/1.1", *(f"{name}: {value}" for name, value in headers.items())]
        sock.settimeout(_deadline_left(self._deadline, self._cap))
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        head = b""
        while not head.endswith(b"\r\n\r\n"):  # one byte at a time: the TLS handshake follows on this socket
            sock.settimeout(_deadline_left(self._deadline, self._cap))
            byte = sock.recv(1)
            if not byte or len(head) > 65536:
                raise OSError("GitHub API proxy tunnel failed")
            head += byte
        if not re.match(rb"HTTP/1\.[01] 200[ \r]", head):
            raise OSError("GitHub API proxy tunnel failed")

    def _secure(self, sock, setup):
        tls = self._context.wrap_socket(sock, server_hostname=self._tunnel_host or self.host,
                                        do_handshake_on_connect=False)
        setup.track(tls)
        tls.settimeout(_deadline_left(self._deadline, self._cap))
        tls.do_handshake()
        return tls

    # --- the request, on the caller's thread --------------------------------------------------------------
    def endheaders(self, message_body=None, *, encode_chunked=False):
        if self.sock is None:
            self.connect()  # outside any send gate: DNS and TLS never hold up a drain
        if not self._writes:
            return super().endheaders(message_body, encode_chunked=encode_chunked)
        if not self._time_to_write():
            raise WriteRefused()
        # The gate stays entered from the final check until the whole request is sent, so a drain that begins in
        # between waits for the transmission instead of finding the write already decided but not yet sent.
        gate = self._send_gate() if self._send_gate is not None else contextlib.nullcontext(True)
        with gate as admitted:
            if admitted and self._before_send is not None:
                admitted = self._before_send()
            if not admitted or not self._time_to_write():
                raise WriteRefused()
            self._admitted = True
            self._gated_deadline = min(self._deadline - REQUEST_TIMEOUT_SECONDS, time.monotonic() + GATED_SEND_SECONDS)
            try:
                super().endheaders(message_body, encode_chunked=encode_chunked)
            finally:
                self._admitted = False
                self._gated_deadline = None

    def send(self, data):
        if self._writes and not self._admitted:
            raise WriteRefused()  # every byte of a write goes out from endheaders, under its final check
        if self.sock is None:
            raise TimeoutError("GitHub connection is not set up")
        # A write sends while holding its gate (the controller's drain lock), so a stalled send must end soon.
        if self._writes:
            self.sock.settimeout(_deadline_left(self._gated_deadline, min(self._cap, GATED_SEND_SECONDS)))
        else:
            self.sock.settimeout(_deadline_left(self._deadline, self._cap))
        super().send(data)


class _DeadlineHTTPS(urllib.request.HTTPSHandler):
    def __init__(self, deadline, before_send, cap, send_gate=None):
        super().__init__()
        self._connection = functools.partial(_DeadlineConnection, deadline=deadline, before_send=before_send, cap=cap,
                                             send_gate=send_gate)

    def do_open(self, http_class, req, **kwargs):
        return super().do_open(self._connection, req, **kwargs)


def _read_response(response, deadline=None):
    """Read a bounded whole response body. Deadline-bound responses use a _DeadlineConnection."""
    if response is None:
        return b""
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("GitHub request deadline reached")
    headers = getattr(response, "headers", None)
    content_length = headers.get("Content-Length") if headers is not None else None
    declared = None
    if content_length is not None:
        try:
            declared = int(content_length)
        except (TypeError, ValueError):
            # Invalid lengths are rejected by http.client while reading; do not treat them as zero here.
            pass
        else:
            if declared > _MAX_RESPONSE_BYTES:
                raise ValueError("GitHub response exceeded the size limit")
    if isinstance(response, (http.client.HTTPResponse, urllib.error.HTTPError)):
        body = response.read(_MAX_RESPONSE_BYTES + 1)
    else:  # injected test transports may expose a minimal file-like response
        body = response.read()
    if len(body) > _MAX_RESPONSE_BYTES:
        raise ValueError("GitHub response exceeded the size limit")
    if declared is not None and len(body) < declared:
        raise http.client.IncompleteRead(body, declared - len(body))
    return body


# Connection, timeout and framing failures (truncated body, bad chunk size). Messages stay fixed: never a body.
_TRANSPORT_ERRORS = (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError)


def _urllib_transport(method, url, headers, body, *, timeout=REQUEST_TIMEOUT_SECONDS, deadline=None, before_send=None,
                      send_gate=None):
    """`send_gate` (a write with a deadline only) is entered for the final check and held while the request is sent."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    opener = _api_opener
    if deadline is not None:
        if deadline - time.monotonic() <= 0:
            if before_send is not None or send_gate is not None:
                raise WriteRefused()
            raise GHError(0, "invitation apply time limit reached")
        timeout = min(timeout, deadline - time.monotonic())
        opener = urllib.request.build_opener(_ApiRedirect(), _DeadlineHTTPS(deadline, before_send, timeout, send_gate))
    try:
        with opener.open(req, timeout=timeout) as r:
            try:
                body = _read_response(r, deadline)
            except _TRANSPORT_ERRORS:
                raise GHError(r.status, "GitHub response was incomplete") from None
            return r.status, dict(r.headers), body
    except urllib.error.HTTPError as e:
        try:
            with e:  # HTTPError wraps the response: keep its status and headers while reading the body
                return e.code, dict(e.headers or {}), _read_response(e, deadline)
        except _TRANSPORT_ERRORS:
            # Preserve that the body was incomplete. A truncated 403 must take
            # the conservative rate-limit path even when it lacks headers.
            return e.code, dict(e.headers or {}), None
    except _TRANSPORT_ERRORS as error:
        raise GHError(0, _transport_failure(error, deadline)) from None


def _transport_failure(error, deadline):
    if isinstance(error, (http.client.HTTPException, ValueError)):
        return "GitHub response was incomplete"
    timeout = isinstance(error, TimeoutError)
    if isinstance(error, urllib.error.URLError):
        timeout = timeout or isinstance(error.reason, TimeoutError)
    if deadline is not None and time.monotonic() >= deadline:
        timeout = True
    return "GitHub request timed out" if timeout else "GitHub connection failed"


class GH:
    """Thin REST client. `transport` is injectable so tests never touch the network."""

    def __init__(self, tokens, transport=None):
        self.tokens = tokens
        self.transport = transport or _urllib_transport
        self.etags = {}          # (owner, url) -> (etag, data)
        self.rate = {}           # owner -> {"remaining": int, "reset": epoch}, for display
        self.limits = {}         # rate-limit bucket -> {"remaining", "limit", "reset"}
        self.backoff_until = {}  # rate-limit bucket -> epoch
        self.token_failures = {}  # owner -> fixed reason from the last failed check_token (never a token or path)

    def _credential(self, owner, purpose, deadline=None):
        """Return (token, rate-limit bucket, source kind), including failure kind."""
        resolve = getattr(self.tokens, "resolve", None)
        if resolve:
            if deadline is not None and isinstance(self.tokens, TokenProvider):
                kind, tok = resolve(owner, purpose, deadline=deadline)
            else:
                kind, tok = resolve(owner, purpose)
        else:  # A provider without resolve(): take the kind it reports alongside its token.
            tok = self.tokens.token(owner, purpose)
            kind = (self.tokens.kind(owner, purpose) if hasattr(self.tokens, "kind") else "pat") if tok else None
        if not tok:
            return None, None, kind
        if kind == "app":
            # App tokens are reissued (installation tokens hourly), but GitHub's limit belongs to the
            # installation or the signed-in user, so a fresh token must inherit the pause and headroom.
            return tok, (owner.casefold(), "app-installation" if purpose == "repo" else "app-user"), kind
        # One token (such as a PAT) can serve several purposes and shares one limit. Keep only a digest.
        return tok, (owner, hashlib.sha256(tok.encode()).hexdigest()[:16]), kind

    def bucket(self, owner, purpose="repo"):
        """The rate-limit bucket requests for this owner and purpose currently use, or None without a token."""
        return self._credential(owner, purpose)[1]

    def request(self, owner, method, path, body=None, use_etag=False, purpose="repo", backoff=None, before_send=None,
                expect_kind=None, deadline=None, send_gate=None):
        """`backoff="ledger"` marks bulk reads that must leave rate-limit headroom for routing and dispatch.

        `before_send` runs after the credential is resolved, which can take minutes while an App token renews,
        and just before the request goes out; when it returns False nothing is sent and WriteRefused is raised.

        `send_gate` (a write) is a context-manager factory for the final send decision: entering it yields whether the
        write may go out, and it stays entered until the whole request is transmitted. With the urllib transport and
        a deadline it is entered after the connection is set up and left before the response is read; with any other
        transport it is held for the whole transport call.
        """
        write = before_send or send_gate
        url = _api_url(API + path if path.startswith("/") and not path.startswith("//") else path)
        if deadline is not None and time.monotonic() >= deadline:
            self._deadline_reached(write)
        try:
            tok, credential, kind = self._credential(owner, purpose, deadline=deadline)
        except (OSError, ValueError) as error:
            # An unreadable or undecodable token store (UnicodeDecodeError is a ValueError) fails before any send.
            # Never fall back to another credential source.
            raise NotSent(0, "credential unavailable") from error
        if deadline is not None and time.monotonic() >= deadline:
            self._deadline_reached(write)
        if not tok:
            if kind == "app-unavailable":
                raise NotSent(0, APP_UNAVAILABLE_REASON)
            raise NotSent(0, "credential unavailable")
        # The caller chose the endpoint for `expect_kind`. A different credential now would send it to the wrong API.
        if expect_kind is not None and kind != expect_kind:
            raise NotSent(0, "GitHub credential changed while choosing the endpoint; retry")
        # Requests sent while limited risk banning the integration, so every caller of the credential waits.
        now = time.time()
        if now < self.backoff_until.get(credential, 0):
            raise RateLimited()
        limit = self.limits.get(credential)
        if (backoff == "ledger" and limit and now < limit["reset"]
                and limit["remaining"] < limit["limit"] * LEDGER_HEADROOM):
            raise RateLimited("rate-limit headroom kept for routing")
        h = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
             "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "cipool"}
        key = (owner, purpose, url)
        if use_etag and key in self.etags:
            h["If-None-Match"] = self.etags[key][0]
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        if deadline is not None and time.monotonic() >= deadline:
            self._deadline_reached(write)
        if before_send is not None and not before_send():
            raise WriteRefused()
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (write is not None and remaining < write_budget_seconds()):
                self._deadline_reached(write)
        if deadline is not None and self.transport is _urllib_transport:
            # The connection checks the deadline and `send_gate` (or `before_send`) again once it is set up, holds the
            # gate while it transmits, and ends the response read at the deadline.
            timeout = REQUEST_TIMEOUT_SECONDS if write is not None else min(REQUEST_TIMEOUT_SECONDS, remaining)
            status, rh, raw = self.transport(method, url, h, data, timeout=timeout, deadline=deadline,
                                             before_send=before_send, send_gate=send_gate)
        elif send_gate is not None:
            with send_gate() as admitted:
                if not admitted:
                    raise WriteRefused()
                status, rh, raw = self.transport(method, url, h, data)
        else:
            status, rh, raw = self.transport(method, url, h, data)
        rh = {k.lower(): v for k, v in rh.items()}
        if "x-ratelimit-remaining" in rh:
            remaining, reset = _number(rh["x-ratelimit-remaining"]), _number(rh.get("x-ratelimit-reset"))
            self.rate[owner] = {"remaining": int(remaining), "reset": int(reset)}
            self.limits[credential] = {"remaining": remaining, "reset": reset,
                                       "limit": _number(rh.get("x-ratelimit-limit"), 5000.0)}
        secondary = status == 403 and (raw is None or b"secondary rate limit" in (raw or b"").lower())
        if status in (403, 429) and ("retry-after" in rh or rh.get("x-ratelimit-remaining") == "0" or status == 429
                                     or secondary):
            now = time.time()
            delay = max(0.0, _number(rh.get("retry-after"), 60.0))
            reset = _number(rh.get("x-ratelimit-reset")) if rh.get("x-ratelimit-remaining") == "0" else 0
            self.backoff_until[credential] = max(self.backoff_until.get(credential, 0), now + delay, reset)
            raise RateLimited(f"rate limited (HTTP {status})")
        if status == 304 and key in self.etags:
            return 304, self.etags[key][1]
        if status >= 400:
            app = getattr(self.tokens, "app", None)
            if app and status == 401 and purpose == "repo":
                app.invalidate_installation(owner)
            if status in (401, 403, 404):
                self.etags.pop(key, None)
            raise GHError(status)
        try:
            parsed = json.loads(raw) if raw else None
        except (ValueError, UnicodeError):
            raise GHError(status, "invalid GitHub JSON") from None
        if use_etag and rh.get("etag"):
            self.etags[key] = (rh["etag"], parsed)
        return status, parsed

    @staticmethod
    def _deadline_reached(write):
        """Nothing was sent. A write reports a refusal (WriteRefused); a read reports a failed request."""
        if write is not None:
            raise WriteRefused()
        raise GHError(0, "invitation apply time limit reached")

    # --- helpers ----------------------------------------------------------
    def _kind(self, owner, purpose="repo"):
        k = getattr(self.tokens, "kind", None)
        return k(owner, purpose) if k else "pat"

    def check_token(self, owner, purpose="repo"):
        """Status code only; the body is never returned.

        When the configured GitHub App has no installation token, `token_failures[owner]` keeps the fixed App
        reason, so a missing credential reads differently from a connection failure. Both report status 0."""
        self.token_failures.pop(owner, None)
        try:
            kind = self._kind(owner) if purpose == "repo" else None
            if kind == "app":
                s, d = self.request(owner, "GET", "/installation/repositories?per_page=1", expect_kind="app")
                if s != 200:
                    return s, ""
                return (s, owner) if isinstance(d, dict) and isinstance(d.get("repositories"), list) else (0, "")
            s, d = self.request(owner, "GET", "/user", purpose=purpose)
            login = (d or {}).get("login", "")
            return (s, login) if login.casefold() == owner.casefold() else (0, "")
        except GHError as e:
            if e.status == 0 and e.args and e.args[0] == f"HTTP 0 {APP_UNAVAILABLE_REASON}":
                self.token_failures[owner] = APP_UNAVAILABLE_REASON
            # A successful status without a complete body cannot confirm the credential check.
            return (0 if 200 <= e.status < 300 else e.status), ""

    def paged(self, owner, path, key=None, purpose="repo", use_etag=False, expect_kind=None, deadline=None):
        out = []
        sep = "&" if "?" in path else "?"
        for page in range(1, 101):
            query = f"{path}{sep}per_page=100"
            if page > 1:
                query += f"&page={page}"
            _, data = self.request(owner, "GET", query, purpose=purpose, use_etag=use_etag,
                                   expect_kind=expect_kind, deadline=deadline)
            items = data.get(key) if key and isinstance(data, dict) else data
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise GHError(0, "unexpected GitHub collection response")
            out.extend(items)
            if len(items) < 100:
                if isinstance(data, dict) and isinstance(data.get("total_count"), int) and len(out) < data["total_count"]:
                    raise GHError(0, "incomplete GitHub collection")
                return out
        raise GHError(0, "GitHub collection exceeds polling limit")

    def list_repos(self, owner):
        kind = self._kind(owner)
        if kind == "app":
            return self.paged(owner, "/installation/repositories", key="repositories", expect_kind="app")
        return self.paged(owner, "/user/repos?affiliation=owner&sort=pushed", expect_kind=kind)

    def require_private_repo(self, owner, repo, github_id=None, *, deadline=None):
        """Confirm the repository is private and active and, when its GitHub ID is known, the same repository."""
        login, _, name = repo.partition("/")
        if not name or login.casefold() != owner.casefold():
            raise GHError(0, "repository owner mismatch")
        _, data = self.request(owner, "GET", f"/repos/{repo}", deadline=deadline)
        if (not isinstance(data, dict) or data.get("private") is not True or data.get("archived") is not False
                or str(data.get("full_name", "")).casefold() != repo.casefold()):
            raise GHError(0, "repository is not confirmed private and active")
        if github_id is not None and data.get("id") != github_id:
            raise GHError(0, "repository was replaced under the same name")
        return data

    def billing_usage(self, owner, year, month):
        _, d = self.request(owner, "GET", f"/users/{owner}/settings/billing/usage?year={year}&month={month}", purpose="plan")
        return d

    def org_billing_usage(self, org, year, month):
        """An organization's usage, read with the installation token (Organization "Administration: read").

        Organizations never sign in, so this uses the repo credential rather than a user token.
        """
        path = f"/organizations/{urllib.parse.quote(org, safe='')}/settings/billing/usage?year={year}&month={month}"
        _, d = self.request(org, "GET", path)
        return d

    def get_variable(self, owner, repo, name="CI_RUNNER"):
        try:
            _, d = self.request(owner, "GET", f"/repos/{repo}/actions/variables/{name}")
            return d.get("value")
        except GHError as e:
            if e.status == 404:
                return None
            raise

    def set_variable(self, owner, repo, value, name="CI_RUNNER", allow=None, *, create=True):
        """Write the variable. `allow` is rechecked before each request; returns False when it refuses one."""
        if allow is not None and not allow():
            return False
        body = {"name": name, "value": value}
        try:
            try:
                self.request(owner, "PATCH", f"/repos/{repo}/actions/variables/{name}", body, before_send=allow)
            except GHError as e:
                if e.status != 404:
                    raise
                if not create:
                    return False
                # The PATCH can take a full request timeout; the repository may have been disabled meanwhile.
                self.request(owner, "POST", f"/repos/{repo}/actions/variables", body, before_send=allow)
        except WriteRefused:
            return False
        return True

    def runs(self, owner, repo, status):
        return self.paged(owner, f"/repos/{repo}/actions/runs?status={status}", "workflow_runs", use_etag=True)

    def run_jobs(self, owner, repo, run_id):
        jobs = self.paged(owner, f"/repos/{repo}/actions/runs/{run_id}/jobs", "jobs", use_etag=True)
        return [_with_final_status(job) for job in jobs]

    def job(self, owner, repo, job_id):
        """One job by ID. Unlike `run_jobs`, this still finds a job of an earlier attempt after a re-run."""
        _, data = self.request(owner, "GET", f"/repos/{repo}/actions/jobs/{job_id}")
        if not isinstance(data, dict) or data.get("id") != job_id:
            raise GHError(0, "unexpected GitHub job response")
        return _with_final_status(data)

    def runners(self, owner, repo):
        return self.paged(owner, f"/repos/{repo}/actions/runners", key="runners")

    def jit_config(self, owner, repo, name, labels, *, allow=None):
        jit, runner_id, _ = self.jit_config_with_labels(owner, repo, name, labels, allow=allow)
        return jit, runner_id

    def jit_config_with_labels(self, owner, repo, name, labels, *, allow=None):
        """(encoded config, runner ID, the labels GitHub reports for the new runner, or None if it lists none)."""
        _, d = self.request(owner, "POST", f"/repos/{repo}/actions/runners/generate-jitconfig",
                            {"name": name, "runner_group_id": 1, "labels": labels, "work_folder": "_work"},
                            before_send=allow)
        if not isinstance(d, dict) or not isinstance(d.get("runner"), dict) or type(d["runner"].get("id")) is not int:
            raise GHError(0, "unexpected runner registration response")
        listed = d["runner"].get("labels")
        names = ([x.get("name") if isinstance(x, dict) else None for x in listed] if isinstance(listed, list) else None)
        if names is not None and not all(isinstance(x, str) for x in names):
            names = None
        return d.get("encoded_jit_config"), d["runner"]["id"], names

    # --- optional collaborator invitations ---------------------------------
    def collaborator_recipient_id(self, owner, user, *, deadline=None):
        _, data = self.request(owner, "GET", f"/users/{user}", deadline=deadline)
        if (not isinstance(data, dict) or data.get("type") != "User"
                or str(data.get("login", "")).lower() != user.lower()
                or type(data.get("id")) is not int or data["id"] <= 0):
            raise GHError(0, "GitHub did not confirm the recipient's user identity")
        return data["id"]

    def collaborator_permission(self, owner, repo, user, *, deadline=None):
        _, role, user_id = self.collaborator_access(owner, repo, user, deadline=deadline)
        return role, user_id

    def collaborator_access(self, owner, repo, user, *, deadline=None):
        """(effective permission, role name, user ID); ("none", "none", None) without access."""
        _, data = self.request(owner, "GET", f"/repos/{repo}/collaborators/{user}/permission", deadline=deadline)
        fields = data if isinstance(data, dict) else {}
        permission, role = fields.get("permission"), fields.get("role_name")
        if not isinstance(permission, str) or not isinstance(role, str):
            raise GHError(0, "GitHub did not confirm the collaborator permission")
        # GitHub reports no access as permission "none" with role_name "" (personal repositories) or "none". The effective
        # permission decides; a role name that disagrees with it (for example a custom role named "none" with "read") is refused.
        no_role = role in ("", "none")
        if (permission == "none") != no_role:
            raise GHError(0, "GitHub did not confirm the collaborator permission")
        if permission == "none":
            return "none", "none", None
        user_data = fields.get("user") or {}
        if not isinstance(user_data, dict):
            raise GHError(0, "GitHub did not confirm the collaborator permission")
        user_id = user_data.get("id")
        if type(user_id) is not int or user_id <= 0:
            raise GHError(0, "GitHub did not confirm the collaborator identity")
        return permission, role, user_id

    def repo_invitations(self, owner, repo, *, deadline=None):
        return self.paged(owner, f"/repos/{repo}/invitations", deadline=deadline)

    def invite_collaborator(self, owner, repo, user, permission, *, allow=None, deadline=None, gate=None):
        """`allow` is checked before the request is prepared; `gate` is GH.request's `send_gate`."""
        body = {"permission": permission} if permission is not None else None
        return self.request(owner, "PUT", f"/repos/{repo}/collaborators/{user}", body,
                            before_send=allow, deadline=deadline, send_gate=gate)

    def delete_runner(self, owner, repo, runner_id):
        try:
            self.request(owner, "DELETE", f"/repos/{repo}/actions/runners/{runner_id}")
        except GHError as e:
            if e.status != 404:
                raise


def ts(s):
    """ISO-8601 -> epoch (None-safe)."""
    if not s:
        return None
    import datetime
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
