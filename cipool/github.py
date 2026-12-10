"""GitHub connector. Tokens are never logged or stored in the database.

Token lookup order per owner (first hit wins):
  1. env  CIPOOL_TOKEN_<OWNER>   (owner upper-cased, non-alphanumerics -> _)
  2. file $CIPOOL_TOKEN_DIR/<owner>   (default ~/.config/cipool/tokens/<owner>, mode 600 or 400;
     a file other users can read is refused and the owner gets no token, see token_file_problem)
  3. `gh auth token --user <owner>`  (never `gh auth switch`)
Accounts are discovered from `gh auth status` plus the token directory.
"""
import hashlib, json, os, re, stat, subprocess, time, urllib.request, urllib.error, urllib.parse
from pathlib import Path

API = "https://api.github.com"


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
    def _default_run(cmd):
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20)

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

    def _gh(self, owner):
        t = None
        try:
            r = self._run(["gh", "auth", "token", "--user", owner])  # never `gh auth switch`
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
            t = self._gh(owner)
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
        t = self._gh(owner)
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


class RateLimited(GHError):
    """Raised before sending a request while the credential waits out, or keeps headroom under, a rate limit."""

    def __init__(self, message="rate-limit backoff"):
        super().__init__(429, message)


class WriteRefused(Exception):
    """Raised instead of sending a request whose `before_send` check refused it. Not a GHError: nothing was sent."""


LEDGER_HEADROOM = 0.2  # bulk ledger reads stop while less than this share of the hourly limit remains
REQUEST_TIMEOUT_SECONDS = 30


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


def _read_response(response, deadline=None):
    if deadline is None:
        return response.read()
    body = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("GitHub request deadline reached")
        sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        if sock is None:
            raise TimeoutError("GitHub response has no deadline-aware socket")
        sock.settimeout(min(REQUEST_TIMEOUT_SECONDS, remaining))
        chunk = response.read1(65536)
        if not chunk:
            return bytes(body)
        body.extend(chunk)


def _urllib_transport(method, url, headers, body, *, timeout=REQUEST_TIMEOUT_SECONDS, deadline=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise GHError(0, "invitation apply time limit reached")
    try:
        with _api_opener.open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), _read_response(r, deadline)
    except urllib.error.HTTPError as e:
        try:
            with e:
                return e.code, dict(e.headers or {}), _read_response(e, deadline)
        except (urllib.error.URLError, TimeoutError, OSError):
            raise GHError(0, "GitHub request timed out") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise GHError(0, "GitHub request timed out" if deadline is not None else "GitHub connection failed") from None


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
                expect_kind=None, deadline=None):
        """`backoff="ledger"` marks bulk reads that must leave rate-limit headroom for routing and dispatch.

        `before_send` runs after the credential is resolved, which can take minutes while an App token renews,
        and just before the request goes out; when it returns False nothing is sent and WriteRefused is raised.
        """
        url = _api_url(API + path if path.startswith("/") and not path.startswith("//") else path)
        if deadline is not None and time.monotonic() >= deadline:
            raise GHError(0, "invitation apply time limit reached")
        tok, credential, kind = self._credential(owner, purpose, deadline=deadline)
        if deadline is not None and time.monotonic() >= deadline:
            raise GHError(0, "invitation apply time limit reached")
        if not tok:
            if kind == "app-unavailable":
                raise GHError(0, APP_UNAVAILABLE_REASON)
            raise GHError(0, "credential unavailable")
        # The caller chose the endpoint for `expect_kind`. A different credential now would send it to the wrong API.
        if expect_kind is not None and kind != expect_kind:
            raise GHError(0, "GitHub credential changed while choosing the endpoint; retry")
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
            if before_send is not None:
                raise WriteRefused()
            raise GHError(0, "invitation apply time limit reached")
        if before_send is not None and not before_send():
            raise WriteRefused()
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (before_send is not None and remaining < REQUEST_TIMEOUT_SECONDS):
                if before_send is not None:
                    raise WriteRefused()
                raise GHError(0, "invitation apply time limit reached")
            if self.transport is _urllib_transport:
                timeout = (REQUEST_TIMEOUT_SECONDS if before_send is not None
                           else min(REQUEST_TIMEOUT_SECONDS, remaining))
                status, rh, raw = self.transport(method, url, h, data, timeout=timeout, deadline=deadline)
            else:
                status, rh, raw = self.transport(method, url, h, data)
        else:
            status, rh, raw = self.transport(method, url, h, data)
        rh = {k.lower(): v for k, v in rh.items()}
        if "x-ratelimit-remaining" in rh:
            remaining, reset = _number(rh["x-ratelimit-remaining"]), _number(rh.get("x-ratelimit-reset"))
            self.rate[owner] = {"remaining": int(remaining), "reset": int(reset)}
            self.limits[credential] = {"remaining": remaining, "reset": reset,
                                       "limit": _number(rh.get("x-ratelimit-limit"), 5000.0)}
        secondary = status == 403 and b"secondary rate limit" in (raw or b"").lower()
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
                s, _ = self.request(owner, "GET", "/installation/repositories?per_page=1", expect_kind="app")
                return s, owner
            s, d = self.request(owner, "GET", "/user", purpose=purpose)
            login = (d or {}).get("login", "")
            return (s, login) if login.casefold() == owner.casefold() else (0, "")
        except GHError as e:
            if e.status == 0 and e.args and e.args[0] == f"HTTP 0 {APP_UNAVAILABLE_REASON}":
                self.token_failures[owner] = APP_UNAVAILABLE_REASON
            return e.status, ""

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
        return self.paged(owner, f"/repos/{repo}/actions/runs/{run_id}/jobs", "jobs", use_etag=True)

    def runners(self, owner, repo):
        return self.paged(owner, f"/repos/{repo}/actions/runners", key="runners")

    def jit_config(self, owner, repo, name, labels, *, allow=None):
        _, d = self.request(owner, "POST", f"/repos/{repo}/actions/runners/generate-jitconfig",
                            {"name": name, "runner_group_id": 1, "labels": labels, "work_folder": "_work"},
                            before_send=allow)
        if not isinstance(d, dict) or not isinstance(d.get("runner"), dict) or type(d["runner"].get("id")) is not int:
            raise GHError(0, "unexpected runner registration response")
        return d.get("encoded_jit_config"), d["runner"]["id"]

    # --- optional collaborator invitations ---------------------------------
    def collaborator_recipient_id(self, owner, user, *, deadline=None):
        _, data = self.request(owner, "GET", f"/users/{user}", deadline=deadline)
        if (not isinstance(data, dict) or data.get("type") != "User"
                or str(data.get("login", "")).lower() != user.lower()
                or type(data.get("id")) is not int or data["id"] <= 0):
            raise GHError(0, "GitHub did not confirm the recipient's user identity")
        return data["id"]

    def collaborator_permission(self, owner, repo, user, *, deadline=None):
        try:
            _, data = self.request(owner, "GET", f"/repos/{repo}/collaborators/{user}/permission", deadline=deadline)
        except GHError as error:
            if error.status == 404:
                return "none", False
            raise
        if not isinstance(data, dict) or not isinstance(data.get("permission"), str):
            raise GHError(0, "GitHub did not confirm the collaborator permission")
        user_data = data.get("user") or {}
        permissions = user_data.get("permissions", {}) if isinstance(user_data, dict) else None
        if not isinstance(permissions, dict):
            raise GHError(0, "GitHub did not confirm the collaborator permission")
        return data["permission"], bool(permissions.get("push"))

    def repo_invitations(self, owner, repo, *, deadline=None):
        return self.paged(owner, f"/repos/{repo}/invitations", deadline=deadline)

    def invite_collaborator(self, owner, repo, user, permission, *, allow=None, deadline=None):
        body = {"permission": permission} if permission is not None else None
        return self.request(owner, "PUT", f"/repos/{repo}/collaborators/{user}", body,
                            before_send=allow, deadline=deadline)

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
