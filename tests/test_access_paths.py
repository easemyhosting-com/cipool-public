"""Phase 0 collaborator access flow. SIMULATED: in-memory DB and a fake GitHub client."""
import os, sys, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool import access
from cipool.db import DB
from cipool.github import GHError

MAIN = "main-user"


def repo(owner, name, private=True, archived=False):
    return {"owner": {"login": owner}, "full_name": f"{owner}/{name}", "private": private, "archived": archived}


class FakeGH:
    def __init__(self, repos=None, perms=None, list_errors=(), perm_errors=(), invite=None, invitations=(),
                 accept_errors=()):
        self.repos, self.perms = repos or {}, perms or {}
        self.list_errors, self.perm_errors, self.accept_errors = set(list_errors), set(perm_errors), set(accept_errors)
        self.invite, self.invitations = invite or {}, list(invitations)
        self.calls = []

    def list_repos(self, owner):
        self.calls.append(("list", owner))
        if owner in self.list_errors:
            raise GHError(403)
        return self.repos.get(owner, [])

    def collaborator_permission(self, owner, full, user):
        self.calls.append(("perm", owner, full, user))
        if full in self.perm_errors:
            raise GHError(500, "boom")
        return self.perms.get(full, ("none", False))

    def invite_collaborator(self, owner, full, user, permission):
        self.calls.append(("invite", owner, full, user, permission))
        r = self.invite.get(full, (201, 1))
        if isinstance(r, Exception):
            raise r
        return r

    def my_invitations(self, user):
        self.calls.append(("invitations", user))
        return self.invitations

    def accept_invitation(self, user, inv_id):
        self.calls.append(("accept", user, inv_id))
        if inv_id in self.accept_errors:
            raise GHError(422)


class Access(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        for login, enabled in (("Main-User", 1), ("alpha-owner", 1), ("beta-owner", 1), ("off-owner", 0)):
            self.db.x("INSERT INTO owners(login, enabled) VALUES(?,?)", (login, enabled))

    def test_plan_classifies_and_never_writes(self):
        gh = FakeGH(repos={"alpha-owner": [repo("alpha-owner", "a1"), repo("alpha-owner", "a2"),
                                           repo("alpha-owner", "old", archived=True), repo("foreign-owner", "f")],
                           "beta-owner": [repo("Beta-Owner", "b1", private=False)]},
                    perms={"alpha-owner/a1": ("write", True), "alpha-owner/a2": ("read", False)},
                    perm_errors={"Beta-Owner/b1"})
        p = access.plan(gh, self.db, MAIN)
        self.assertEqual(p["ok"], [{"owner": "alpha-owner", "repo": "alpha-owner/a1", "private": True, "permission": "write"}])
        self.assertEqual(p["need"], [{"owner": "alpha-owner", "repo": "alpha-owner/a2", "private": True, "permission": "read"}])
        self.assertEqual(p["archived"], [{"owner": "alpha-owner", "repo": "alpha-owner/old", "private": True}])
        self.assertEqual(p["errors"], [{"owner": "beta-owner", "repo": "Beta-Owner/b1", "error": "HTTP 500 boom"}])
        # main account (case-insensitive) and disabled owners are skipped; only reads happen
        self.assertEqual([c[1] for c in gh.calls if c[0] == "list"], ["alpha-owner", "beta-owner"])
        self.assertTrue(all(c[0] in ("list", "perm") for c in gh.calls))
        self.assertTrue(all(c[3] == MAIN for c in gh.calls if c[0] == "perm"))

    def test_plan_owner_filter_and_list_error(self):
        gh = FakeGH(list_errors={"beta-owner"})
        p = access.plan(gh, self.db, MAIN, owners=["beta-owner"])
        self.assertEqual(p, {"need": [], "ok": [], "archived": [], "errors": [{"owner": "beta-owner", "error": "HTTP 403"}]})
        self.assertEqual(gh.calls, [("list", "beta-owner")])

    def test_apply_reports_each_result(self):
        p = {"need": [{"owner": "alpha-owner", "repo": "alpha-owner/a"}, {"owner": "alpha-owner", "repo": "alpha-owner/b"},
                      {"owner": "beta-owner", "repo": "beta-owner/c"}]}
        gh = FakeGH(invite={"alpha-owner/a": (201, 11), "alpha-owner/b": (204, None), "beta-owner/c": GHError(422, "x")})
        self.assertEqual(access.apply(gh, p, MAIN), [
            {"repo": "alpha-owner/a", "result": "invited", "invitation": 11},
            {"repo": "alpha-owner/b", "result": "already had access", "invitation": None},
            {"repo": "beta-owner/c", "result": "failed: HTTP 422 x"}])
        self.assertEqual(gh.calls[0], ("invite", "alpha-owner", "alpha-owner/a", MAIN, "push"))

    def test_accept_only_managed_owners(self):
        def inv(i, owner): return {"id": i, "repository": {"owner": {"login": owner}, "full_name": f"{owner}/r"}}
        gh = FakeGH(invitations=[inv(1, "ALPHA-owner"), inv(2, "stranger-owner"), inv(3, "off-owner"), inv(4, "beta-owner")],
                    accept_errors={4})
        self.assertEqual(access.accept(gh, self.db, MAIN), [
            {"repo": "ALPHA-owner/r", "result": "accepted"},
            {"repo": "stranger-owner/r", "result": "skipped (not a managed owner)"},
            {"repo": "off-owner/r", "result": "accepted"},
            {"repo": "beta-owner/r", "result": "failed: HTTP 422"}])
        self.assertEqual([c for c in gh.calls if c[0] == "accept"], [("accept", MAIN, 1), ("accept", MAIN, 3), ("accept", MAIN, 4)])
        self.assertEqual(gh.calls[0], ("invitations", MAIN))

    def test_verify_summarises_plan(self):
        gh = FakeGH(repos={"alpha-owner": [repo("alpha-owner", "a"), repo("alpha-owner", "b"),
                                           repo("alpha-owner", "z", archived=True)]},
                    perms={"alpha-owner/a": ("admin", True)}, list_errors={"beta-owner"})
        self.assertEqual(access.verify(gh, self.db, MAIN), {"ok": 1, "missing": ["alpha-owner/b"], "archived": 1,
                                                             "errors": [{"owner": "beta-owner", "error": "HTTP 403"}]})


if __name__ == "__main__":
    unittest.main()
