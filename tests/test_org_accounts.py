"""Organization accounts. SIMULATED: fake GitHub transport and App; nothing touches the network.
Never run against a real organization: the billing response shape is GitHub's documented one, assumed here."""
from contextlib import closing
import copy, json, os, sqlite3, sys, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cipool.db import DB
from cipool.engine import DEFAULTS, Engine
from cipool.github import GH

NOW = 1_800_000_000.0  # 2027-01-15 UTC


class FakeApp:
    def __init__(self, types):
        self.types = types

    def configured(self): return True
    def account_type(self, owner): return self.types.get(owner.casefold())
    def invalidate_installation(self, owner): pass
    def status(self, owners): return {"configured": True, "slug": "example-app", "owners": {}}


class FakeTokens:
    def __init__(self, app, accounts):
        self.app, self._accounts, self.refused = app, accounts, {}

    def accounts(self): return list(self._accounts)
    def resolve(self, owner, purpose="repo"): return ("app", "inst-" + owner) if purpose == "repo" else ("none", None)
    def kind(self, owner, purpose="repo"): return self.resolve(owner, purpose)[0]
    def token(self, owner, purpose="repo"): return self.resolve(owner, purpose)[1]


def repo(owner, name, private=True, rid=None):
    return {"id": rid or abs(hash(name)) % 10_000, "name": name, "full_name": f"{owner}/{name}",
            "owner": {"login": owner}, "private": private, "archived": False}


class Transport:
    def __init__(self):
        self.calls, self.vars, self.repos = [], {}, []
        self.billing = (200, {"usageItems": []})

    def __call__(self, method, url, headers, body):
        path = url.replace("https://api.github.com", "")
        self.calls.append((method, path))
        reply = lambda status, data: (status, {}, json.dumps(data).encode())
        if path.startswith("/installation/repositories"):
            return reply(200, {"total_count": len(self.repos), "repositories": self.repos})
        if path.startswith("/organizations/") and "/settings/billing/usage" in path:
            return reply(*self.billing)
        if path.startswith("/repos/") and path.count("/") == 3:
            found = [r for r in self.repos if r["full_name"] == path[len("/repos/"):]]
            return reply(200, found[0]) if found else reply(404, {})
        if "/actions/variables" in path:
            name = "/".join(path.split("/")[2:4])
            if method == "GET":
                return reply(200, {"value": self.vars[name]}) if name in self.vars else reply(404, {})
            self.vars[name] = json.loads(body)["value"]
            return reply(204 if method == "PATCH" else 201, {})
        if "/actions/runs?created=" in path:
            return reply(200, {"workflow_runs": [], "total_count": 0})
        return reply(500, {"message": "unhandled " + path})


def engine(accounts=("example-org",), types=None, cfg_extra=None, live=False):
    db = DB(":memory:")
    transport = Transport()
    tokens = FakeTokens(FakeApp(types if types is not None else {"example-org": "organization"}), accounts)
    cfg = copy.deepcopy(DEFAULTS)
    cfg["placement"]["enabled"] = False
    cfg.update(cfg_extra or {})
    e = Engine(db, gh=GH(tokens, transport=transport), cfg=cfg, run=lambda *a, **k: None, now=lambda: NOW)
    e._sync_inventory = lambda: None
    db.put("apply", "1" if live else "0")
    return e, db, transport


class Migration(unittest.TestCase):
    def test_old_owner_rows_become_users_with_an_empty_billing_note(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "cipool.db")
            with closing(sqlite3.connect(path)) as c, c:
                c.execute("CREATE TABLE owners(login TEXT PRIMARY KEY, allowance_minutes INTEGER)")
                c.execute("INSERT INTO owners VALUES('legacy-user', 3000)")
            db = DB(path)
            DB(path)  # idempotent
            self.assertEqual(db.q("SELECT login, allowance_minutes, account_type, billing_note FROM owners"),
                             [{"login": "legacy-user", "allowance_minutes": 3000, "account_type": "user",
                               "billing_note": ""}])


class Discovery(unittest.TestCase):
    def test_org_installation_lists_its_repositories_and_enables_none(self):
        e, db, t = engine(cfg_extra={"auto_enable_private": True, "organization_allowance_minutes": 3000})
        t.repos = [repo("example-org", "service"), repo("example-org", "site", private=False),
                   repo("other-org", "stray")]
        e.discover()
        self.assertEqual(db.one("SELECT account_type, allowance_minutes, token_ok, token_kind FROM owners"),
                         {"account_type": "organization", "allowance_minutes": 3000, "token_ok": 1,
                          "token_kind": "app"})
        self.assertEqual(db.q("SELECT full_name, private, enabled FROM repos ORDER BY full_name"),
                         [{"full_name": "example-org/service", "private": 1, "enabled": 0},
                          {"full_name": "example-org/site", "private": 0, "enabled": 0}])
        self.assertFalse([c for c in t.calls if c[1].startswith(("/user", "/users/"))])

    def test_existing_row_keeps_its_allowance_when_found_to_be_an_organization(self):
        e, db, _ = engine()
        db.x("INSERT INTO owners(login, allowance_minutes) VALUES('example-org', 50000)")
        e.discover()
        self.assertEqual(db.one("SELECT account_type, allowance_minutes FROM owners"),
                         {"account_type": "organization", "allowance_minutes": 50000})

    def test_users_keep_auto_enable_and_unknown_type_keeps_the_stored_one(self):
        e, db, t = engine(accounts=("example-user",), types={}, cfg_extra={"auto_enable_private": True})
        t.repos = [repo("example-user", "tool")]
        e.discover()
        self.assertEqual(db.one("SELECT account_type, allowance_minutes FROM owners"),
                         {"account_type": "user", "allowance_minutes": 2000})
        self.assertEqual(db.one("SELECT enabled FROM repos")["enabled"], 1)

    def test_invalid_organization_allowance_is_refused(self):
        for value in (-1, 1.5, "3000", True):
            with self.assertRaises(ValueError):
                engine(cfg_extra={"organization_allowance_minutes": value})

    def test_snapshot_reports_type_and_note(self):
        e, db, _ = engine()
        e.discover()
        owner = e.snapshot()["owners"][0]
        self.assertEqual((owner["account_type"], owner["billing_note"]), ("organization", ""))


class Billing(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.t = engine(live=True)
        self.t.repos = [repo("example-org", "service", rid=7)]
        self.e.discover()
        self.db.x("UPDATE repos SET enabled=1, workflow_verified=1")
        self.db.x("UPDATE owners SET allowance_minutes=1000, reserve_minutes=100")

    def billing_paths(self):
        return [path for _, path in self.t.calls if "/billing/" in path]

    def test_reads_org_usage_with_the_installation_token_and_routes(self):
        self.t.billing = (200, {"usageItems": [
            {"date": "2027-01-10T00:00:00Z", "product": "actions", "sku": "Actions Linux", "unitType": "Minutes",
             "quantity": 950, "organizationName": "Example-Org", "repositoryName": "service"}]})
        rows = self.e.router.run(apply=True)
        self.assertEqual(self.billing_paths(), ["/organizations/example-org/settings/billing/usage?year=2027&month=1"])
        self.assertEqual(rows[0]["used"], 950)
        # 50 minutes left is under the reserve, but with no pool machine online the repository stays hosted.
        self.assertEqual(self.t.vars, {"example-org/service": '"ubuntu-latest"'})
        self.assertEqual(self.db.one("SELECT usage_source, billing_note FROM owners"),
                         {"usage_source": "exact", "billing_note": ""})

    def test_permission_not_accepted_leaves_a_note_and_writes_nothing(self):
        self.t.billing = (403, {"message": "Resource not accessible by integration"})
        rows = self.e.router.run(apply=True)
        note = self.db.one("SELECT billing_note FROM owners")["billing_note"]
        self.assertIn("HTTP 403", note)
        self.assertIn("Organization Administration (read)", note)
        self.assertIsNone(rows[0]["used"])
        self.assertEqual(rows[0]["applied"], 0)
        self.assertFalse([c for c in self.t.calls if c[0] in ("PATCH", "POST") and "/variables" in c[1]])
        self.assertEqual(self.t.vars, {})
        # Accepting the permission clears the note on the next read.
        self.t.billing = (200, {"usageItems": []})
        self.e.router.run(apply=True)
        self.assertEqual(self.db.one("SELECT billing_note FROM owners")["billing_note"], "")

    def test_items_for_another_organization_are_rejected(self):
        self.t.billing = (200, {"usageItems": [{"product": "actions", "sku": "Actions Linux", "unitType": "Minutes",
                                                "quantity": 5, "organizationName": "other-org"}]})
        rows = self.e.router.run(apply=True)
        self.assertIsNone(rows[0]["used"])
        self.assertIn("invalid response", self.db.one("SELECT billing_note FROM owners")["billing_note"])
        self.assertEqual(self.t.vars, {})

    def test_dry_run_reads_but_never_writes(self):
        self.db.put("apply", "0")
        self.e.router.run(apply=False)
        self.assertEqual(len(self.billing_paths()), 1)
        self.assertEqual(self.t.vars, {})


if __name__ == "__main__":
    unittest.main()
