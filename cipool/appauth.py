"""GitHub App authentication (no third-party dependencies).

Two kinds of token come out of one App:
  * installation token  (about 1 hour, minted from the App's private key): variables, runs, runners, JIT registration.
  * user access token   (device flow, one sign-in per owner; expiring, refreshed automatically): the billing
    "Plan" user permission, which an installation token cannot carry.

Files (all mode 0600, directory 0700), default ~/.config/cipool/app/ or $CIPOOL_APP_DIR. A file other users
can read is refused, as for token files (see cipool.github.token_file_problem):
    app.json              app_id, slug, owner login/type, client_id, client_secret, pem path
    app.pem               private key
    users/<owner>.json    user token + refresh token
Nothing here is ever logged or stored in the SQLite database. The RS256 signature is made with the
`openssl` command line tool so the project stays stdlib-only.
"""
import base64, datetime, fcntl, html, json, os, re, secrets, subprocess, tempfile, threading, time, urllib.parse, webbrowser
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

from .github import _urllib_transport, TokenProvider, GHError, token_file_problem

API = "https://api.github.com"
OAUTH = "https://github.com/login"
GITHUB_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")


def app_dir():
    return os.environ.get("CIPOOL_APP_DIR") or os.path.join(os.path.expanduser("~"), ".config", "cipool", "app")


def _write_private(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_private(path):
    """Read a credential file, raising PermissionError when other users could read or replace it."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    problem = token_file_problem(os.fstat(fd))  # before fdopen, which raises on a directory
    if problem:
        os.close(fd)
        raise PermissionError(f"{os.path.basename(path)} refused: {problem}")
    with os.fdopen(fd, encoding="utf-8") as file:
        return file.read()


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def make_jwt(app_id, pem_path, now=None, run=subprocess.run, *, deadline=None):
    now = int(now or time.time())
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    body = _b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id)}).encode())
    msg = f"{head}.{body}".encode()
    timeout = 15
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("GitHub App token deadline reached")
    r = run(["openssl", "dgst", "-sha256", "-sign", pem_path], input=msg, capture_output=True, timeout=timeout)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError("openssl could not sign the App JWT (is openssl installed and the key readable?)")
    return f"{head}.{body}.{_b64(r.stdout)}"


def app_manifest(name, redirect_url, public=False):
    """GitHub App manifest. Permissions are the minimum cipool needs."""
    return {
        "name": name,
        "url": "https://github.com",
        "description": "Billing-aware CI routing and a shared self-hosted runner pool.",
        "public": public,  # a private App can only be installed on its owner's account
        "redirect_url": redirect_url,
        "hook_attributes": {"url": "https://example.invalid/cipool-unused", "active": False},
        "default_permissions": {
            "metadata": "read",
            "actions": "read",             # list runs, jobs, runners
            "actions_variables": "write",  # write the CI_RUNNER variable
            "administration": "write",     # register runners, invite collaborators
            "plan": "read",                # billing usage (user permission, VERIFY it is accepted in the manifest)
            # Organization billing usage, read with the installation token. Read only: Administration write at
            # organization level would also allow changing org settings.
            "organization_administration": "read",
        },
        "default_events": [],
    }


class AppAuth:
    def __init__(self, http=None, run=subprocess.run, now=None, directory=None):
        self.http = http or _urllib_transport
        self.run = run
        self.now = now or time.time
        self.dir = directory or app_dir()
        self._inst_tok = {}   # owner -> (token, expires_epoch)
        self._inst_id = {}    # owner -> installation id
        self._types = {}      # casefolded owner -> 'user' | 'organization', from the latest installation list
        self._owner_retry_at = 0.0
        self._cfg = None
        self.refused = ""  # why the App's own files were refused, for status; never a path or secret

    # --- config -------------------------------------------------------------
    @property
    def cfg_path(self):
        return os.path.join(self.dir, "app.json")

    def present(self):
        """Whether App settings exist, even when the file or key cannot be read right now. Installation-scoped
        requests must not fall back to another identity in that state."""
        if self._cfg is not None or self.refused:
            return True
        try:
            os.lstat(self.cfg_path)  # a dangling symlink is still an App settings entry
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return True  # Cannot tell (for example, a directory without search permission): not "absent".

    def config(self):
        if self._cfg is not None:
            # Recheck the file on every use: permissions loosened after loading must stop the App too.
            try:
                problem = token_file_problem(os.stat(self.cfg_path))
            except OSError:
                problem = None  # removed after loading; the cached copy came from a file that passed
            if problem:
                self.refused = f"{os.path.basename(self.cfg_path)} refused: {problem}"
                self._cfg = None
                return None
        if self._cfg is None and os.path.isfile(self.cfg_path):
            try:
                self._cfg = json.loads(_read_private(self.cfg_path))
            except PermissionError as error:
                self.refused = str(error)
                return None
        return self._cfg

    def configured(self):
        c = self.config()
        if not (c and c.get("app_id") and os.path.isfile(c.get("pem_path", ""))):
            return False
        try:
            problem = token_file_problem(os.stat(c["pem_path"]))
        except OSError:
            return False
        if problem:
            self.refused = f"{os.path.basename(c['pem_path'])} refused: {problem}"
            return False
        self.refused = ""
        return True

    def save_app(self, conv):
        pem_path = os.path.join(self.dir, "app.pem")
        _write_private(pem_path, conv["pem"])
        owner = conv.get("owner") if isinstance(conv.get("owner"), dict) else {}
        owner_type = {"Organization": "organization", "User": "user"}.get(owner.get("type"))
        cfg = {"app_id": conv["id"], "slug": conv["slug"], "client_id": conv["client_id"],
               "client_secret": conv["client_secret"], "pem_path": pem_path, "html_url": conv.get("html_url", ""),
               "owner_login": owner.get("login") or None, "owner_type": owner_type}
        _write_private(self.cfg_path, json.dumps(cfg, indent=2))
        self._cfg = cfg

    def known_owners(self):
        """Accounts with a saved usage sign-in, plus accounts that installed the App.

        Installations matter for onboarding: a new account must be discoverable before its owner signs in.
        """
        d = os.path.join(self.dir, "users")
        names = [f[:-5] for f in os.listdir(d) if f.endswith(".json")] if os.path.isdir(d) else []
        if self.configured():
            try:
                names += [i["account"] for i in self.installations() if not i["suspended"]]
            except (GHError, OSError, RuntimeError, KeyError, TypeError, ValueError):
                pass  # discovery still works from saved sign-ins; the next cycle retries
        return sorted({name.casefold() for name in names})

    # --- raw HTTP -----------------------------------------------------------
    def _api(self, method, path, bearer, body=None, *, deadline=None):
        h = {"Authorization": f"Bearer {bearer}", "Accept": "application/vnd.github+json",
             "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "cipool"}
        data = json.dumps(body).encode() if body is not None else None
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("GitHub App token deadline reached")
        if deadline is not None and self.http is _urllib_transport:
            s, _, raw = self.http(method, API + path, h, data, deadline=deadline)
        else:
            s, _, raw = self.http(method, API + path, h, data)
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("GitHub App token deadline reached")
        return s, (json.loads(raw) if raw else {})

    def _form(self, url, fields):
        h = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded", "User-Agent": "cipool"}
        s, _, raw = self.http("POST", url, h, urllib.parse.urlencode(fields).encode())
        return s, (json.loads(raw) if raw else {})

    def jwt(self, *, deadline=None):
        if not self.configured():
            raise RuntimeError(self.refused or "no GitHub App configured")
        c = self.config()
        token = make_jwt(c["app_id"], c["pem_path"], self.now(), self.run, deadline=deadline)
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("GitHub App token deadline reached")
        return token

    # --- installation tokens -------------------------------------------------
    def installation_id(self, owner, *, deadline=None):
        if not isinstance(owner, str) or not GITHUB_LOGIN.fullmatch(owner):
            return None
        if owner in self._inst_id:
            return self._inst_id[owner]
        organization = self.account_type(owner) == "organization"
        s, d = self._api("GET", f"/{'orgs' if organization else 'users'}/{owner}/installation",
                         self.jwt(deadline=deadline), deadline=deadline)
        if s == 404 and self.account_type(owner) is None:
            # Not listed yet in this process: an organization's installation lives under /orgs.
            s, d = self._api("GET", f"/orgs/{owner}/installation", self.jwt(deadline=deadline), deadline=deadline)
        if s != 200:
            return None
        self._inst_id[owner] = d["id"]
        return d["id"]

    def repository_installation(self, repo):
        """Look up the configured App's installation for one validated OWNER/REPO."""
        return self._api("GET", f"/repos/{repo}/installation", self.jwt())

    def read_installation_repository(self, installation_id, repo):
        """Read one repository with a temporary, repository-scoped metadata token."""
        jwt = self.jwt()
        status, data = self._api("POST", f"/app/installations/{int(installation_id)}/access_tokens", jwt,
                                 {"repositories": [repo.split("/")[1]], "permissions": {"metadata": "read"}})
        if status != 201:
            return status, None
        return self._api("GET", f"/repos/{repo}", data["token"])

    def invalidate_installation(self, owner):
        self._inst_id.pop(owner, None)
        self._inst_tok.pop(owner, None)

    def installation_token(self, owner, *, deadline=None):
        cached = self._inst_tok.get(owner)
        if cached and cached[1] - 300 > self.now():
            return cached[0]
        try:
            iid = self.installation_id(owner, deadline=deadline)
            if not iid:
                return None
            s, d = self._api("POST", f"/app/installations/{iid}/access_tokens",
                             self.jwt(deadline=deadline), deadline=deadline)
            if s != 201:
                if s in (401, 403, 404):
                    self.invalidate_installation(owner)
                return None
            token, expires_at = d["token"], d["expires_at"]
            if not isinstance(token, str) or not token.strip():
                return None
            expiry = datetime.datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                return None
            exp = expiry.timestamp()
            if exp <= self.now():
                return None
        except Exception:
            return None
        self._inst_tok[owner] = (token, exp)
        return token

    def installations(self):
        s, d = self._api("GET", "/app/installations", self.jwt())
        if s != 200:
            raise GHError(s, "cannot list installations")
        out = [{"id": i["id"], "account": i["account"]["login"],
                "type": "organization" if i["account"].get("type") == "Organization" else "user",
                "repository_selection": i.get("repository_selection"), "suspended": bool(i.get("suspended_at"))}
               for i in d]
        self._types = {item["account"].casefold(): item["type"] for item in out}
        self._fill_owner_metadata()
        return out

    def _fill_owner_metadata(self):
        """Backfill the App owner in older local configs without making discovery depend on this metadata."""
        cfg = self.config()
        if not cfg or cfg.get("owner_login") or self.now() < self._owner_retry_at:
            return
        self._owner_retry_at = self.now() + 3600
        try:
            status, data = self._api("GET", "/app", self.jwt())
        except (GHError, OSError, RuntimeError, ValueError, TypeError, KeyError):
            return
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get("owner"), dict):
            return
        owner = data["owner"]
        login, owner_type = owner.get("login"), {"Organization": "organization", "User": "user"}.get(owner.get("type"))
        if not isinstance(login, str) or not GITHUB_LOGIN.fullmatch(login) or owner_type is None:
            return
        cfg["owner_login"], cfg["owner_type"] = login, owner_type
        try:
            _write_private(self.cfg_path, json.dumps(cfg, indent=2))
        except OSError:
            return
        self._cfg = cfg

    def account_type(self, owner):
        """'organization' or 'user' for an account the App is installed on, or None when not listed."""
        return self._types.get(owner.casefold()) if isinstance(owner, str) else None

    # --- device flow (user tokens) -------------------------------------------
    def device_start(self):
        s, d = self._form(f"{OAUTH}/device/code", {"client_id": self.config()["client_id"]})
        if s != 200 or "device_code" not in d:
            raise RuntimeError("device flow not available: enable 'Device Flow' in the GitHub App settings "
                               f"({d.get('error_description') or d.get('error') or s})")
        return d

    def device_poll(self, dev, owner, sleep=time.sleep):
        """Poll until approved. Verifies the approving account IS `owner`, else discards the token."""
        interval = int(dev.get("interval", 5))
        deadline = self.now() + int(dev.get("expires_in", 900))
        while self.now() < deadline:
            s, d = self._form(f"{OAUTH}/oauth/access_token", {
                "client_id": self.config()["client_id"], "device_code": dev["device_code"],
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
            err = d.get("error")
            if err == "authorization_pending":
                sleep(interval)
            elif err == "slow_down":
                interval = int(d.get("interval", interval + 5)); sleep(interval)
            elif err:
                raise RuntimeError(f"sign-in failed: {err}")
            elif d.get("access_token"):
                return self._store_user(owner, d)
            else:
                sleep(interval)
        raise RuntimeError("sign-in timed out")

    def _store_user(self, owner, d):
        s, who = self._api("GET", "/user", d["access_token"])
        login = (who or {}).get("login", "")
        if s != 200 or login.lower() != owner.lower():
            raise RuntimeError(f"you approved as '{login or 'unknown'}', but this sign-in was for '{owner}'. "
                               "Sign in to GitHub as the right account (or use a private window) and try again.")
        now = self.now()
        rec = {"access_token": d["access_token"], "refresh_token": d.get("refresh_token", ""),
               "expires_at": now + int(d.get("expires_in", 28800)) if d.get("expires_in") else 0,
               "refresh_expires_at": now + int(d.get("refresh_token_expires_in", 0)) if d.get("refresh_token_expires_in") else 0}
        _write_private(self._user_path(owner), json.dumps(rec))
        return login

    def _user_path(self, owner):
        if not GITHUB_LOGIN.fullmatch(owner):
            raise ValueError("invalid GitHub login")
        return os.path.join(self.dir, "users", f"{owner.casefold()}.json")

    def _existing_user_path(self, owner):
        path = self._user_path(owner)
        folder = Path(path).parent
        if Path(path).is_file() or not folder.is_dir():
            return path
        matches = [item for item in folder.iterdir() if item.name.casefold() == Path(path).name]
        return str(matches[0]) if len(matches) == 1 else path

    def user_status(self, owner):
        try:
            p = self._existing_user_path(owner)
            rec = json.loads(_read_private(p))
        except PermissionError as error:
            return {"signed_in": False, "refused": str(error)}
        except (OSError, ValueError):
            return {"signed_in": False}
        now = self.now()
        return {"signed_in": True, "expires_in_s": int(rec["expires_at"] - now) if rec.get("expires_at") else None,
                "refreshable": self._can_refresh(rec, now)}

    @staticmethod
    def _can_refresh(record, now):
        expires = record.get("refresh_expires_at")
        return bool(record.get("refresh_token")) and (not expires or expires > now)

    def user_token(self, owner):
        try:
            p = self._existing_user_path(owner)
        except (OSError, ValueError):
            return None
        if not os.path.isfile(p):
            return None
        fd = os.open(p + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                return self._refresh_user_token(p)
            except (OSError, GHError, ValueError, KeyError):
                return None

    def _refresh_user_token(self, p):
        rec = json.loads(_read_private(p))
        now = self.now()
        expires = rec.get("expires_at")
        if not expires or expires - 300 > now:
            return rec["access_token"]
        valid_token = rec["access_token"] if expires > now else None
        if not self._can_refresh(rec, now):
            return valid_token
        c = self.config()
        s, d = self._form(f"{OAUTH}/oauth/access_token", {
            "client_id": c["client_id"], "client_secret": c["client_secret"],
            "grant_type": "refresh_token", "refresh_token": rec["refresh_token"]})
        if s != 200 or "access_token" not in d:
            return valid_token if expires > self.now() else None
        now = self.now()
        rec = {"access_token": d["access_token"], "refresh_token": d.get("refresh_token", rec["refresh_token"]),
               "expires_at": now + int(d.get("expires_in", 28800)),
               "refresh_expires_at": now + int(d.get("refresh_token_expires_in", 0)) if d.get("refresh_token_expires_in") else 0}
        _write_private(p, json.dumps(rec))
        return rec["access_token"]

    def status(self, owners):
        """File-only status for the dashboard (no network calls)."""
        configured = self.configured()
        c = self.config() or {}
        status = {"configured": configured, "slug": c.get("slug", ""),
                  "owner_login": c.get("owner_login"), "owner_type": c.get("owner_type"),
                  "owners": {o: self.user_status(o) for o in owners}}
        if not configured and self.refused:
            status["refused"] = self.refused
        return status


def make_tokens():
    return TokenProvider(app=AppAuth())


# --- manifest flow: creates the GitHub App with two clicks -----------------------
def convert_manifest_code(code, http=None):
    http = http or _urllib_transport
    s, _, raw = http("POST", f"{API}/app-manifests/{urllib.parse.quote(code, safe='')}/conversions",
                     {"Accept": "application/vnd.github+json", "User-Agent": "cipool"}, b"")
    d = json.loads(raw) if raw else {}
    if s != 201:
        raise RuntimeError(f"GitHub rejected the manifest code (HTTP {s})")
    return d


class DashboardOnboarding:
    """Keep GitHub's short-lived setup state in the controller process."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()        # guards short-lived state read by every dashboard poll
        self.setup_lock = threading.Lock()  # serializes App creation; held across GitHub calls
        self.pending_app = None
        self.billing = {}
        self._billing_active = False
        self._billing_expires_at = 0.0

    def start_app(self, owner, name, redirect, organization=False, visibility="private"):
        if not isinstance(owner, str) or not GITHUB_LOGIN.fullmatch(owner):
            raise ValueError("Enter the GitHub account that will own the App.")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 34:
            raise ValueError("Enter a GitHub App name of 1–34 characters.")
        if visibility not in ("private", "public"):
            raise ValueError("Choose private (single-owner) or public (cross-account) App visibility.")
        with self.lock:
            if self.app.configured():
                raise ValueError("A GitHub App is already configured.")
            state = secrets.token_urlsafe(32)
            self.pending_app = (state, owner.casefold(), time.monotonic() + 600)
        path = f"/organizations/{owner}/settings/apps/new" if organization else "/settings/apps/new"
        return {"url": f"https://github.com{path}?state={state}",
                "manifest": app_manifest(name.strip(), redirect, public=visibility == "public")}

    def finish_app(self, state, code):
        with self.lock:
            pending = self.pending_app
            if not pending or not secrets.compare_digest(pending[0].encode(), state.encode()) or pending[2] < time.monotonic() or not code:
                raise ValueError("This GitHub App setup expired. Start again from the dashboard.")
            self.pending_app = None
        # Network calls happen outside self.lock so dashboard polling never waits on GitHub.
        with self.setup_lock:
            if self.app.configured():
                raise ValueError("A GitHub App is already configured.")
            result = convert_manifest_code(code, self.app.http)
            if (result.get("owner") or {}).get("login", "").casefold() != pending[1]:
                raise ValueError("GitHub created the App under a different account. Switch accounts and try again.")
            try:
                self.app.save_app(result)
            except OSError:
                # GitHub has already registered the App, and its private key was only returned once.
                slug = str(result.get("slug") or "")
                raise ValueError(
                    f"GitHub created the App{' ' + slug if slug else ''}, but its credentials could not be saved on "
                    "this host. Fix write access to the cipool app folder, delete that App in your GitHub "
                    "developer settings, then start App setup again.") from None

    def billing_status(self):
        with self.lock:
            if self.billing.get("pending") and self._billing_expires_at <= time.monotonic():
                self.billing = {
                    "owner": self.billing.get("owner", ""),
                    "pending": False,
                    "message": "Billing sign-in expired. Start again from the dashboard.",
                }
            return self.billing.copy()

    def start_billing(self, owner):
        if not isinstance(owner, str) or not GITHUB_LOGIN.fullmatch(owner):
            raise ValueError("Enter the GitHub login that will authorize billing.")
        if not self.app.configured():
            raise ValueError("Create the GitHub App first.")
        if getattr(self.app, "account_type", lambda _owner: None)(owner) == "organization":
            raise ValueError("Organizations do not sign in: CIPool reads their usage with the App installation. "
                             "An organization owner accepts the App's Organization Administration (read) permission.")
        with self.lock:
            if self._billing_active:
                raise ValueError("Finish the current GitHub sign-in before starting another.")
            self._billing_active = True
            self.billing = {"owner": owner, "pending": True}
            self._billing_expires_at = time.monotonic() + 900  # reserve the slot, then call GitHub unlocked
        try:
            device = self.app.device_start()
            verification = urllib.parse.urlsplit(device["verification_uri"])
            if verification.scheme != "https" or verification.netloc != "github.com":
                raise ValueError("GitHub returned an unexpected sign-in URL.")
            code = device["user_code"]
            if not isinstance(code, str) or not code.strip():
                raise ValueError("GitHub returned an invalid sign-in code.")
            expires_in = min(max(int(device.get("expires_in", 900)), 0), 900)
        except BaseException:
            with self.lock:
                self.billing = {}
                self._billing_active = False
                self._billing_expires_at = 0.0
            raise

        with self.lock:
            # Keep only display data in status. The device_code remains local to this method/thread.
            self.billing = {"owner": owner, "pending": True, "user_code": code,
                            "verification_url": device["verification_uri"]}
            self._billing_expires_at = time.monotonic() + expires_in

        def poll():
            message = "Billing authorization failed or expired. Sign in as the requested account and try again."
            try:
                self.app.device_poll(device, owner)
                message = "Billing authorized. Refresh inventory to load the account and repositories."
            except (RuntimeError, ValueError, OSError):
                pass
            finally:
                with self.lock:
                    self.billing = {"owner": owner, "pending": False, "message": message}
                    self._billing_active = False
                    self._billing_expires_at = 0.0

        threading.Thread(target=poll, daemon=True).start()
        return {"url": device["verification_uri"], "code": code}


def run_manifest_flow(name="cipool", org=None, port=8788, open_browser=True, http=None, directory=None, timeout=600,
                      visibility="private"):
    """Serve a local page that posts the manifest to GitHub, then store the returned App credentials.

    Run this on a machine with a browser (or port-forward 8788) while signed in to GitHub as the account
    that should OWN the App (your main account). Returns the saved app slug.
    """
    state = secrets.token_urlsafe(16)
    redirect = f"http://127.0.0.1:{port}/callback"
    if visibility not in ("private", "public"):
        raise ValueError("Choose private (single-owner) or public (cross-account) App visibility.")
    manifest = app_manifest(name, redirect, public=visibility == "public")
    target = (f"https://github.com/organizations/{org}/settings/apps/new" if org else "https://github.com/settings/apps/new")
    result = {}
    done = threading.Event()
    auth = AppAuth(http=http, directory=directory)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def _page(self, body, code=200):
            b = f"<!doctype html><meta charset=utf-8><title>cipool</title><body style='font:16px system-ui;max-width:640px;margin:48px auto;padding:0 16px'>{body}".encode()
            self.send_response(code); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path == "/":
                man = html.escape(json.dumps(manifest), quote=True)
                visibility_text = ("Public: other GitHub account owners can install this shared App."
                                   if visibility == "public" else "Private: only the App owner can install this App.")
                self._page(f"<h2>Create the cipool GitHub App</h2><p>{visibility_text} Each account owner separately "
                           f"chooses which repositories to include during installation. Be signed in as the account "
                           f"that should own the App.</p>"
                           f"<form method=post action='{html.escape(target)}?state={state}'>"
                           f"<input type=hidden name=manifest value='{man}'><button style='font:inherit;padding:8px 16px'>Continue to GitHub</button></form>")
            elif u.path == "/callback":
                if q.get("state", [""])[0] != state or not q.get("code"):
                    return self._page("<h2>Rejected</h2><p>State mismatch. Start again.</p>", 400)
                try:
                    conv = convert_manifest_code(q["code"][0], http)
                    auth.save_app(conv)
                    result["slug"], result["html_url"] = conv["slug"], conv.get("html_url", "")
                    self._page(f"<h2>App created: {html.escape(conv['slug'])}</h2><p>Credentials saved to {html.escape(auth.dir)} (owner-only).</p>"
                               f"<ol><li>Open <a href='{html.escape(conv.get('html_url',''))}'>the App settings</a> and tick "
                               f"<b>Enable Device Flow</b>.</li><li>Run <code>cipool app install</code> and install it on each account.</li>"
                               f"<li>Run <code>cipool auth login OWNER</code> for each personal account (billing sign-in; organizations skip this).</li></ol><p>You can close this tab.</p>")
                except Exception as e:  # noqa: BLE001
                    result["error"] = str(e)
                    self._page(f"<h2>Failed</h2><p>{html.escape(str(e))}</p>", 500)
                done.set()
            else:
                self._page("not found", 404)

    srv = HTTPServer(("127.0.0.1", port), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{port}/"
    print(f"Open {url} in a browser signed in to GitHub as the App owner.", flush=True)
    if open_browser:
        try: webbrowser.open(url)
        except Exception: pass
    done.wait(timeout)
    srv.shutdown()
    srv.server_close()
    t.join()
    if "error" in result:
        raise RuntimeError(result["error"])
    if "slug" not in result:
        raise RuntimeError("timed out waiting for GitHub")
    return result["slug"]
