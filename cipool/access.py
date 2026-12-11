"""Preview and send optional collaborator invitations for explicitly selected repositories."""
import contextlib
import re
import secrets
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass

from .github import GHError, NotSent, RateLimited, WriteRefused, write_budget_seconds

ROLES = {"read": "pull", "write": "push"}
MAX_GRANTS = 5
MIN_APPLY_SECONDS = 75
# Allow roughly one second per request for preflight, final checks, a PUT, and direct-grant confirmation reads.
# At the batch limit the budget is 115 seconds, below the dashboard's 120-second request timeout.
APPLY_SECONDS_PER_GRANT = 15
FINAL_CHECK_SECONDS = 6
CONFIRM_SECONDS = 5
MAX_PREVIEW_SECONDS = 75
PREVIEW_TTL = 300
MAX_PREVIEWS = 64
LOGIN = r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}"
# A GitHub account name, including an Enterprise Managed User's `_shortcode` suffix. Callers bound it to 39 characters.
ACCOUNT = LOGIN + r"(?:_[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*)?"
RECIPIENT_LOGIN = re.compile(r"(?=.{1,39}\Z)" + ACCOUNT)
# Repository owners exclude Enterprise Managed User shortcodes: the credential layer (PAT and App lookups) cannot
# authenticate them, and a `_` owner would otherwise fall through to another credential source. Revisit before supporting.
REPO = re.compile(r"(?=[^/]{1,39}/)" + LOGIN + r"/(?!\.{1,2}$)[a-zA-Z0-9_.-]{1,100}")


class ScopeChanged(ValueError):
    """An approved invitation batch could no longer be sent as previewed."""


@dataclass(frozen=True)
class Grant:
    repo: str
    role: str
    github_id: int
    owner: str
    owner_id: int
    owner_type: str


@dataclass(frozen=True)
class Preview:
    recipient: str
    recipient_id: int
    grants: tuple[Grant, ...]

    def display(self):
        return {
            "recipient": self.recipient,
            "grants": [{"repo": grant.repo, "role": grant.role} for grant in self.grants],
        }


def _recipient(main):
    if not isinstance(main, str) or not RECIPIENT_LOGIN.fullmatch(main):
        raise ValueError("Configure a valid main_account before inviting collaborators.")
    return main.lower()


def _eligible(db, recipient, *, deadline=None):
    return db.q("""SELECT r.full_name, r.owner, r.github_id FROM repos r
                   JOIN owners o ON o.login=r.owner
                   WHERE r.enabled=1 AND r.private=1 AND r.archived=0 AND r.accessible=1
                     AND o.enabled=1 AND typeof(r.github_id)='integer' AND r.github_id>0
                     AND lower(o.login)<>? ORDER BY r.full_name""", (recipient,), deadline=deadline)


def candidates(db, main):
    recipient = _recipient(main)
    return {"recipient": recipient, "max_grants": MAX_GRANTS, "repositories": [
        {"repo": row["full_name"], "github_id": row["github_id"], "roles": list(ROLES)}
        for row in _eligible(db, recipient)
        if REPO.fullmatch(row["full_name"]) and row["full_name"].split("/")[0].lower() == row["owner"].lower()
    ]}


def _object_id(value):
    if isinstance(value, dict) and type(value.get("id")) is int and value["id"] > 0:
        return value["id"]
    return None


def _private_repo(gh, repo, owner, github_id, *, deadline=None):
    """Live repository details, refused unless GitHub reports its visibility as private (internal or missing is not)."""
    details = gh.require_private_repo(owner, repo, github_id, deadline=deadline)
    if details.get("visibility") != "private":
        raise ValueError(f"{repo} is not private.")
    return details


def _identity(gh, repo, owner, github_id, recipient, *, deadline=None):
    details = _private_repo(gh, repo, owner, github_id, deadline=deadline)
    if _object_id(details) != github_id:
        raise ValueError(f"GitHub did not confirm the recorded repository identity for {repo}.")
    repo_owner = details.get("owner")
    owner_id = _object_id(repo_owner)
    if owner_id is None or str(repo_owner.get("login", "")).lower() != owner.lower():
        raise ValueError(f"{repo} no longer belongs to the selected account.")
    owner_type = repo_owner.get("type")
    if owner_type not in ("User", "Organization"):
        raise ValueError(f"GitHub did not confirm the owner type of {repo}.")
    return owner_id, owner_type, gh.collaborator_recipient_id(owner, recipient, deadline=deadline)


def _check_no_access(gh, grant, recipient, recipient_id, *, deadline=None):
    if any(inv.get("expired") is not True and _object_id(inv.get("invitee")) in (None, recipient_id)
           for inv in gh.repo_invitations(grant.owner, grant.repo, deadline=deadline)):
        raise ValueError(f"{grant.repo} has a pending invitation for {recipient} or an unknown recipient.")
    # Check effective access last in case the recipient accepted an invitation during the listing.
    role, _ = gh.collaborator_permission(grant.owner, grant.repo, recipient, deadline=deadline)
    if role != "none":
        raise ValueError(f"{recipient} already has access to {grant.repo}.")


def preview(gh, db, main, selection, *, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + MAX_PREVIEW_SECONDS
    recipient = _recipient(main)
    if not isinstance(selection, list) or not 1 <= len(selection) <= MAX_GRANTS:
        raise ValueError(f"Select 1 to {MAX_GRANTS} repositories with explicit roles.")
    eligible = {}
    ambiguous = set()
    try:
        rows = _eligible(db, recipient, deadline=deadline)
    except sqlite3.Error:
        raise GHError(0, "Invitation repository inventory could not be confirmed.") from None
    for row in rows:
        key = row["full_name"].casefold()
        if key in eligible:
            ambiguous.add(key)
        else:
            eligible[key] = row
    selected = {}
    for item in selection:
        if not isinstance(item, dict) or set(item) not in ({"repo", "role"}, {"repo", "role", "github_id"}):
            raise ValueError("Each selection must contain a repository and a role.")
        repo, role = item["repo"], item["role"]
        if not isinstance(repo, str) or not REPO.fullmatch(repo) or not isinstance(role, str) or role not in ROLES:
            raise ValueError("Choose an owner/repository and either the read or write role.")
        key = repo.casefold()
        if key in selected:
            raise ValueError(f"Select a single role for {repo}.")
        row = None if key in ambiguous else eligible.get(key)
        if row is None or ("github_id" in item and
                           (type(item["github_id"]) is not int or item["github_id"] != row["github_id"])):
            raise ValueError(f"{repo} is no longer an eligible admitted repository.")
        selected[key] = row, role

    grants = []
    recipient_id = None
    for row, role in selected.values():
        owner_id, owner_type, observed_recipient_id = _identity(
            gh, row["full_name"], row["owner"], row["github_id"], recipient, deadline=deadline,
        )
        if role == "read" and owner_type != "Organization":
            raise ValueError(f"GitHub only supports the write collaborator role for personal repository {row['full_name']}.")
        if recipient_id is not None and recipient_id != observed_recipient_id:
            raise ValueError("GitHub returned conflicting recipient identities.")
        recipient_id = observed_recipient_id
        grant = Grant(row["full_name"], role, row["github_id"], row["owner"], owner_id, owner_type)
        _check_no_access(gh, grant, recipient, recipient_id, deadline=deadline)
        grants.append(grant)
    return Preview(recipient, recipient_id, tuple(grants))


def apply(gh, db, main, approved, *, stopping=lambda: False, gate=None):
    """Send the approved invitations. The optional controller gate yields admission and holds its send lock through
    transmission. Once drain starts, the gate refuses new sends while shutdown waits for any admitted transmission."""
    gate = gate if gate is not None else contextlib.nullcontext(True)
    limit = apply_seconds(len(approved.grants))
    deadline = time.monotonic() + limit
    with _batch_operation(db) as acquired:
        if not acquired:
            raise ScopeChanged("Another invitation batch is in progress. Review a new preview.")
        return _apply(gh, db, main, approved, stopping, deadline, gate, limit)


def apply_seconds(grants):
    """The apply time limit for a batch, including the last send and its confirmation reserve."""
    return max(MIN_APPLY_SECONDS, write_budget_seconds() + CONFIRM_SECONDS + grants * APPLY_SECONDS_PER_GRANT)


def _granted(gh, grant, recipient, expected_recipient_id, deadline):
    """After HTTP 204 (no invitation was created), whether the recipient holds exactly the approved role when read now.

    GitHub also answers 204 for a user who already has access, so this does not show that the request created it."""
    try:
        identity = _identity(gh, grant.repo, grant.owner, grant.github_id, recipient, deadline=deadline)
        if identity != (grant.owner_id, grant.owner_type, expected_recipient_id):
            return False
        permission, role, observed_recipient_id = gh.collaborator_access(grant.owner, grant.repo, recipient,
                                                                         deadline=deadline)
        # The permission endpoint is addressed by repository name and does not return a repository ID. Check identity
        # after reading the permission so a name replacement during that read cannot confirm access to another repo.
        identity_after_read = _identity(gh, grant.repo, grant.owner, grant.github_id, recipient, deadline=deadline)
        if identity_after_read != (grant.owner_id, grant.owner_type, expected_recipient_id):
            return False
    except (GHError, ValueError):
        return False
    # Both the effective permission and the role name must be the approved standard role (a write permission
    # reported with a read role name is not a read grant).
    return permission == role == grant.role and observed_recipient_id == expected_recipient_id


def _in_scope(db, approved, deadline):
    current = {row["full_name"]: (row["owner"], row["github_id"])
               for row in _eligible(db, approved.recipient, deadline=deadline)}
    return all(current.get(grant.repo) == (grant.owner, grant.github_id) for grant in approved.grants)


@contextlib.contextmanager
def _batch_operation(db):
    """Turn only operation-lock acquisition failures into a no-send scope error."""
    try:
        operation = db.operation("collaborator-invitations", blocking=False)
        acquired = operation.__enter__()
    except OSError as error:
        raise ScopeChanged("Could not acquire the invitation batch lock. No invitations sent.") from error
    try:
        yield acquired
    except BaseException:
        operation.__exit__(*sys.exc_info())
        raise
    else:
        operation.__exit__(None, None, None)


def _apply(gh, db, main, approved, stopping, deadline, gate, limit):
    selection = [{"repo": grant.repo, "role": grant.role, "github_id": grant.github_id}
                 for grant in approved.grants]
    write_deadline = deadline - CONFIRM_SECONDS
    write_budget = write_budget_seconds()
    required = write_budget + CONFIRM_SECONDS
    # The preflight stops early enough to leave the first grant's own checks and its send reserve.
    preflight_deadline = write_deadline - write_budget - FINAL_CHECK_SECONDS
    try:
        current = preview(gh, db, main, selection, deadline=preflight_deadline)
    except (ValueError, GHError, sqlite3.Error) as error:
        raise ScopeChanged(f"Invitation scope could not be confirmed. No invitations sent. {error}") from error
    if current != approved:
        raise ScopeChanged("Invitation scope changed. No invitations sent. Review a new preview.")

    def may_send():
        return not stopping() and deadline - time.monotonic() >= required

    @contextlib.contextmanager
    def admit():
        """Serialize final admission with database writers and hold the drain lock through request transmission."""
        guard_budget = write_deadline - write_budget - time.monotonic()
        if guard_budget <= 0:
            gate_context = gate() if callable(gate) else gate
            with gate_context:
                yield False
            return
        guard = db.write_guard(timeout=guard_budget)
        try:
            guard.__enter__()
        except sqlite3.Error:
            gate_context = gate() if callable(gate) else gate
            with gate_context:
                yield False
            return
        try:
            try:
                in_scope = may_send() and _in_scope(db, approved, deadline)
            except sqlite3.Error:
                in_scope = False
            # The SQLite write guard prevents a CLI or dashboard update from disabling a repository after this query.
            # If a drain starts first it refuses the send; if it starts later it waits until transmission completes.
            gate_context = gate() if callable(gate) else gate
            with gate_context as admitted_by_gate:
                yield admitted_by_gate and in_scope and may_send()
        finally:
            guard.__exit__(None, None, None)

    def allowed():
        with admit() as admitted:
            return admitted

    if not allowed():
        raise ScopeChanged("Invitation scope changed or the controller is stopping. No invitations sent.")
    results = []
    blocked = None
    for grant in approved.grants:
        result = {"repo": grant.repo, "role": grant.role}
        check_deadline = deadline - required
        if blocked is None and time.monotonic() >= deadline:
            blocked = f"Invitation apply exceeded its {limit}-second time limit."
        if blocked is None and stopping():
            blocked = "The controller is stopping."
        if blocked is None and time.monotonic() >= check_deadline:
            result.update(outcome="skipped", detail=f"Invitation apply stopped with less than {required} seconds remaining.")
        if blocked is None and "outcome" not in result:
            try:
                # The full batch passed preflight. Recheck this grant before its own request too.
                identity = _identity(gh, grant.repo, grant.owner, grant.github_id, approved.recipient,
                                     deadline=check_deadline)
                if identity != (grant.owner_id, grant.owner_type, approved.recipient_id):
                    raise ValueError("GitHub repository owner or recipient identity changed.")
                _check_no_access(gh, grant, approved.recipient, approved.recipient_id, deadline=check_deadline)
                # The repository can become public or internal during the checks above, so confirm it is private last.
                _private_repo(gh, grant.repo, grant.owner, grant.github_id, deadline=check_deadline)
            except RateLimited as error:
                result.update(outcome="skipped", detail=str(error))
            except (GHError, ValueError) as error:
                blocked = f"Invitation scope could not be confirmed. {error}"
        if blocked is None and "outcome" not in result:
            try:
                # GitHub offers no create-only or conditional collaborator write, so a grant added after the last
                # check above can still be replaced by this PUT. This residual risk is recorded in ROADMAP.md.
                permission = ROLES[grant.role] if grant.owner_type == "Organization" else None
                status, invite = gh.invite_collaborator(grant.owner, grant.repo, approved.recipient,
                                                        permission, gate=admit, deadline=write_deadline)
            except WriteRefused:
                blocked = (
                    f"Invitation apply stopped with less than {required} seconds remaining."
                    if deadline - time.monotonic() < required
                    else "Scope changed or the controller is stopping."
                )
            except NotSent as error:
                # No credential or no connection: nothing reached GitHub, so the rest of the batch can continue.
                result.update(outcome="failed", detail=str(error))
            except GHError as error:
                # A 4xx means GitHub refused the request and wrote nothing. Any other error may have written an
                # invitation, so stop the batch; grants after it are reported as skipped.
                outcome = "failed" if 400 <= error.status < 500 else "unconfirmed"
                result.update(outcome=outcome, detail=str(error))
                if outcome == "unconfirmed":
                    blocked = "A previous invitation could not be confirmed."
            else:
                invitation_id = _object_id(invite)
                if status == 201:
                    if (invitation_id is not None
                            and _object_id(invite.get("repository")) == grant.github_id
                            and _object_id(invite.get("invitee")) == approved.recipient_id
                            and invite.get("permissions") == grant.role):
                        result.update(outcome="invited", invitation=invitation_id)
                    else:
                        # GitHub created an invitation that may not be the one approved. Send nothing more.
                        result.update(outcome="unconfirmed", detail="GitHub did not confirm the approved invitation.")
                        blocked = ("A previous invitation in this batch did not match the approved repository, "
                                   "recipient and role.")
                elif status == 204 and _granted(gh, grant, approved.recipient, approved.recipient_id, deadline):
                    # Organization members and Enterprise Managed Users get access directly, without an invitation.
                    result.update(outcome="granted")
                else:
                    # The PUT may have changed access that CIPool cannot confirm, so send nothing more.
                    result.update(outcome="unconfirmed", detail="GitHub did not confirm the approved access.")
                    blocked = "A previous grant could not be confirmed."
        if blocked is not None and "outcome" not in result:
            if not results:
                raise ScopeChanged(f"No invitations sent. {blocked}")
            result.update(outcome="skipped", detail=blocked)
        results.append(result)
    return results


class PendingPreviews:
    """Single-use dashboard previews scoped to this controller process."""

    def __init__(self):
        self._pending = {}
        self._lock = threading.Lock()

    def store(self, approved):
        with self._lock:
            now = time.monotonic()
            self._pending = {key: value for key, value in self._pending.items() if value[0] > now}
            if len(self._pending) >= MAX_PREVIEWS:
                raise ScopeChanged("Too many outstanding previews. Cancel a preview or wait for it to expire.")
            key = secrets.token_urlsafe(32)
            self._pending[key] = (now + PREVIEW_TTL, approved)
            return key

    def take(self, key):
        with self._lock:
            entry = self._pending.pop(key, None)
        if entry is None or entry[0] <= time.monotonic():
            raise ScopeChanged("Preview expired, was canceled, or was already used. Review a new preview.")
        return entry[1]
