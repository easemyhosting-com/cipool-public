"""Phase 0 access: make the main account a write collaborator on every other owner's repos.

Flow (spec 6.1): plan (dry run) -> owner approves -> apply (invite) -> accept (as main account) -> verify.
Each owner's own credential is used per call; `gh auth switch` is never used. Archived repos are reported
separately and never changed.
"""
from .github import GHError


def _owner_repos(gh, owner):
    return gh.list_repos(owner)


def plan(gh, db, main, owners=None):
    """Return {"need": [...], "ok": [...], "archived": [...], "errors": [...]} without changing anything."""
    out = {"need": [], "ok": [], "archived": [], "errors": []}
    for o in db.q("SELECT login FROM owners WHERE enabled=1 ORDER BY login"):
        login = o["login"]
        if login.lower() == main.lower() or (owners and login not in owners):
            continue
        try:
            repos = _owner_repos(gh, login)
        except GHError as e:
            out["errors"].append({"owner": login, "error": str(e)})
            continue
        for r in repos:
            if r["owner"]["login"].lower() != login.lower():
                continue
            row = {"owner": login, "repo": r["full_name"], "private": r["private"]}
            if r.get("archived"):
                out["archived"].append(row)
                continue
            try:
                perm, push = gh.collaborator_permission(login, r["full_name"], main)
            except GHError as e:
                out["errors"].append({"owner": login, "repo": r["full_name"], "error": str(e)})
                continue
            row["permission"] = perm
            (out["ok"] if push else out["need"]).append(row)
    return out


def apply(gh, p, main):
    """Invite `main` with push permission on every repo in plan()['need']. Returns result rows."""
    res = []
    for r in p["need"]:
        try:
            status, inv = gh.invite_collaborator(r["owner"], r["repo"], main, "push")
            res.append({"repo": r["repo"], "result": "already had access" if status == 204 else "invited", "invitation": inv})
        except GHError as e:
            res.append({"repo": r["repo"], "result": f"failed: {e}"})
    return res


def accept(gh, db, main):
    """As the main account, accept pending invitations from managed owners only."""
    managed = {o["login"].lower() for o in db.q("SELECT login FROM owners")}
    res = []
    for inv in gh.my_invitations(main):
        owner = inv["repository"]["owner"]["login"]
        if owner.lower() not in managed:
            res.append({"repo": inv["repository"]["full_name"], "result": "skipped (not a managed owner)"})
            continue
        try:
            gh.accept_invitation(main, inv["id"])
            res.append({"repo": inv["repository"]["full_name"], "result": "accepted"})
        except GHError as e:
            res.append({"repo": inv["repository"]["full_name"], "result": f"failed: {e}"})
    return res


def verify(gh, db, main):
    p = plan(gh, db, main)
    return {"ok": len(p["ok"]), "missing": [r["repo"] for r in p["need"]], "archived": len(p["archived"]), "errors": p["errors"]}
