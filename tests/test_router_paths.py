"""SIMULATED: router branches driven through the fake GitHub transport. No network."""
import datetime
import unittest
import urllib.parse
from unittest import mock

from prometheus_client import REGISTRY

from cipool.github import GHError, ts
from cipool.router import HOSTED, fleet_value, hosted_minutes
from cipool.usage import DAY, HISTORY_LOOKBACK
from test_cipool import NOW, add_machine, add_repo, make_engine

PERIOD = datetime.datetime.fromtimestamp(NOW, datetime.timezone.utc)


def item(**kw):
    return {"product": "Actions", "sku": "Actions Linux", "unitType": "Minutes", "quantity": 10, **kw}


def writes(g):
    return [c for c in g.calls if c[0] in ("PATCH", "POST") and "variables" in c[1]]


class HostedMinutes(unittest.TestCase):
    def test_rejects_non_dict_item(self):
        with self.assertRaisesRegex(ValueError, "invalid billing item"):
            hosted_minutes({"usageItems": ["bad"]}, None)

    def test_date_in_period_counts_and_other_month_rejected(self):
        self.assertEqual(hosted_minutes({"usageItems": [item(date=PERIOD.strftime("%Y-%m-01"))]}, None,
                                        period=PERIOD), 10)
        other = (PERIOD.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        with self.assertRaisesRegex(ValueError, "unexpected billing item date"):
            hosted_minutes({"usageItems": [item(date=other)]}, None, period=PERIOD)

    def test_real_response_shape(self):
        """Shape observed from GitHub on 2026-12-01: UTC timestamps, bare repository names, dollar fields."""
        day = PERIOD.strftime("%Y-%m-01T00:00:00Z")
        money = {"pricePerUnit": 0.006, "grossAmount": 0.06, "discountAmount": 0.06, "netAmount": 0}
        usage = {"usageItems": [
            item(date=day, repositoryName="priv", quantity=10, **money),
            item(date=PERIOD.strftime("%Y-%m-%dT10:42:24Z"), sku="Actions Linux ARM", repositoryName="priv", quantity=5),
            item(date=day, sku="Actions storage", unitType="GigabyteHours", repositoryName="priv", quantity=3.5),
            item(date=day, repositoryName="pub", quantity=99),
        ]}
        self.assertEqual(hosted_minutes(usage, {"priv": True, "pub": False}, period=PERIOD), 15)
        other = (PERIOD.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m-%dT23:59:59Z")
        with self.assertRaisesRegex(ValueError, "unexpected billing item date"):
            hosted_minutes({"usageItems": [item(date=other)]}, None, period=PERIOD)

    def test_non_minute_units_skipped(self):
        self.assertEqual(hosted_minutes({"usageItems": [item(unitType="GigabyteHours", quantity=99), item()]}, None), 10)

    def test_negative_bool_and_infinite_quantities_rejected(self):
        for bad in (-1, True, float("nan")):
            with self.assertRaisesRegex(ValueError, "invalid billing quantity"):
                hosted_minutes({"usageItems": [item(quantity=bad)]}, None)
        with self.assertRaisesRegex(ValueError, "invalid billing total"):
            hosted_minutes({"usageItems": [item(quantity=1e308), item(quantity=1e308)]}, None)


class RouterPaths(unittest.TestCase):
    def setUp(self):
        self.e, self.db, self.g, self.sh = make_engine()
        self.addCleanup(self.db._mem.close)
        self.r = self.e.router
        add_repo(self.db, "alice/a1")
        add_repo(self.db, "bob/b1")
        add_machine(self.db, "m1")
        near = {"usageItems": [item(quantity=1900, repositoryName="a1")]}
        self.g.usage["alice"] = near
        self.g.usage["bob"] = {"usageItems": [item(quantity=1900, repositoryName="b1")]}

    def test_repo_filter_scopes_to_owner_and_rejects_unknown_or_mismatch(self):
        self.assertEqual(self.r.run(apply=True, repo_filter="alice/missing"), [])
        self.assertEqual(self.r.run(apply=True, owner_filter="bob", repo_filter="alice/a1"), [])
        self.assertEqual(writes(self.g), [])
        rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual([r["repo"] for r in rows], ["alice/a1"])
        self.assertEqual(self.g.vars, {"alice/a1": fleet_value()})

    def test_hosted_recovery_requires_exact_managed_value_and_identity(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) VALUES(?,?,?,?,?,1)",
                  ("alice/a1", "alice", 44, fleet_value(), NOW))
        self.db.put("apply", 1)
        self.r._start_cycle()
        state = {"value": fleet_value(), "writes": []}
        self.r.gh._kind = lambda owner: "app"
        self.r.gh.require_private_repo = lambda *args: None
        self.r.gh.get_variable = lambda *args: state["value"]
        def write(owner, repo, value, **kwargs):
            state["writes"].append((value, kwargs))
            state["value"] = value
            return True
        self.r.gh.set_variable = write
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(state["value"], HOSTED)
        self.assertEqual(state["writes"][0][0], HOSTED)
        self.assertFalse(state["writes"][0][1]["create"])
        self.assertTrue(callable(state["writes"][0][1]["allow"]))
        self.assertIsNone(self.db.one("SELECT * FROM managed_variables WHERE repo='alice/a1'"))

    def test_hosted_recovery_completes_if_a_retry_already_observes_hosted(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) VALUES(?,?,?,?,?,1)",
                  ("alice/a1", "alice", 44, fleet_value(), NOW))
        self.db.put("apply", 1)
        self.r._start_cycle()
        self.r.gh._kind = lambda owner: "app"
        self.r.gh.require_private_repo = lambda *args: None
        self.r.gh.get_variable = lambda *args: HOSTED
        self.r.gh.set_variable = lambda *args, **kwargs: self.fail("already-hosted recovery must not write")
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertIsNone(self.db.one("SELECT * FROM managed_variables WHERE repo='alice/a1'"))
        self.assertEqual(self.db.one("SELECT ci_runner FROM repos WHERE full_name='alice/a1'")["ci_runner"], HOSTED)

    def test_hosted_recovery_rechecks_admission_after_credential_resolution(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) VALUES(?,?,?,?,?,1)",
                  ("alice/a1", "alice", 44, fleet_value(), NOW))
        self.db.put("apply", 1)
        self.r._start_cycle()
        self.r.gh._kind = lambda owner: "app"
        self.r.gh.require_private_repo = lambda *args: None
        self.r.gh.get_variable = lambda *args: fleet_value()
        writes_seen = []

        def write(owner, repo, value, *, allow, create):
            self.db.put("apply", 0)  # Simulate mode changing while credentials are resolved.
            if allow():
                writes_seen.append(value)
                return True
            return False

        self.r.gh.set_variable = write
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(writes_seen, [])
        self.assertIsNotNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))

    def test_hosted_recovery_refuses_write_when_repository_is_replaced_during_read(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) VALUES(?,?,?,?,?,1)",
                  ("alice/a1", "alice", 44, fleet_value(), NOW))
        self.db.put("apply", 1)
        self.r._start_cycle()
        self.r.gh._kind = lambda owner: "app"
        self.r.gh.require_private_repo = lambda *args: None

        def read_then_replace(*args):
            # Discovery records a replacement repository with the same name while the read is outstanding.
            self.db.x("UPDATE repos SET github_id=45 WHERE full_name='alice/a1'")
            return fleet_value()

        self.r.gh.get_variable = read_then_replace
        self.g.vars["alice/a1"] = fleet_value()
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(writes(self.g), [])
        self.assertEqual(self.g.vars["alice/a1"], fleet_value())
        row = self.db.one("SELECT recovery_pending,recovery_status FROM managed_variables WHERE repo='alice/a1'")
        self.assertEqual(row["recovery_pending"], 1)
        self.assertIn("identity", row["recovery_status"])

    def test_hosted_recovery_leaves_time_for_normal_routing(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) VALUES(?,?,?,?,?,1)",
                  ("alice/a1", "alice", 44, fleet_value(), NOW))
        self.db.put("apply", 1)
        clock = [NOW]
        self.r.now = lambda: clock[0]
        self.r._start_cycle()
        self.r.gh._kind = lambda owner: "app"
        self.r.gh.require_private_repo = lambda *args: clock.__setitem__(0, clock[0] + 235)
        self.r.gh.get_variable = lambda *args: (clock.__setitem__(0, clock[0] + 10) or fleet_value())
        writes_seen = []
        self.r.gh.set_variable = lambda *args, **kwargs: writes_seen.append(args)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(writes_seen, [])
        self.assertLess(clock[0], self.r._write_deadline)

    def test_slow_successful_reads_can_reach_recovery_write(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) VALUES(?,?,?,?,?,1)",
                  ("alice/a1", "alice", 44, fleet_value(), NOW))
        self.db.put("apply", 1)
        clock = [NOW]
        self.r.now = lambda: clock[0]
        self.r._start_cycle()
        self.r.gh._kind = lambda owner: "app"
        self.r.gh.require_private_repo = lambda *args: clock.__setitem__(0, clock[0] + 35)
        self.r.gh.get_variable = lambda *args: (clock.__setitem__(0, clock[0] + 30) or fleet_value())
        writes_seen = []
        self.r.gh.set_variable = lambda owner, repo, value, **kwargs: writes_seen.append(value) or True
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(writes_seen, [HOSTED])

    def test_slow_first_app_resolution_retries_with_cached_token_next_cycle(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) VALUES(?,?,?,?,?,1)",
                  ("alice/a1", "alice", 44, fleet_value(), NOW))
        self.db.put("apply", 1)
        self.r.cfg["router_interval_s"] = 400
        clock = [NOW]
        self.r.now = lambda: clock[0]
        self.r._start_cycle()
        resolutions = [0]

        def resolve(owner):
            resolutions[0] += 1
            if resolutions[0] == 1:
                clock[0] += 120  # Initial installation lookup and token mint; the App caches the token.
            return "app"

        self.r.gh._kind = resolve
        self.r.gh.require_private_repo = lambda *args: clock.__setitem__(0, clock[0] + 30)
        value = [fleet_value()]

        def get_variable(*args):
            clock[0] += 30
            return value[0]

        self.r.gh.get_variable = get_variable
        writes_seen = []

        def set_variable(owner, repo, updated, **kwargs):
            writes_seen.append(updated)
            value[0] = updated
            return True

        self.r.gh.set_variable = set_variable
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(writes_seen, [])
        self.assertIsNotNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))

        self.r._start_cycle()
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(writes_seen, [HOSTED])

    def test_slow_recovery_rotates_to_later_repositories_next_cycle(self):
        add_repo(self.db, "alice/a2")
        for repo, github_id in (("alice/a1", 44), ("alice/a2", 45)):
            self.db.x("UPDATE repos SET github_id=? WHERE full_name=?", (github_id, repo))
            self.db.x("""INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending)
                         VALUES(?,?,?,?,?,1)""", (repo, "alice", github_id, fleet_value(), NOW))
        self.db.put("apply", 1)
        clock = [NOW]
        self.r.now = lambda: clock[0]
        self.r.gh._kind = lambda owner: "app"
        self.r.gh.get_variable = lambda *args: fleet_value()
        attempted_writes = []
        self.r.gh.set_variable = lambda owner, repo, value, **kwargs: attempted_writes.append(repo) or True

        def slow_first_repo(owner, repo, github_id):
            if repo == "alice/a1":
                clock[0] += 241

        self.r.gh.require_private_repo = slow_first_repo
        self.r._start_cycle()
        self.r._recover_hosted(True, "alice", None, None)
        self.assertEqual(self.db.get("hosted_recovery_cursor"), "alice/a1")
        self.assertEqual(attempted_writes, [])

        clock[0] = NOW + 100
        self.r._start_cycle()
        self.r._recover_hosted(True, "alice", None, None)
        self.assertEqual(attempted_writes[0], "alice/a2")

    def test_hosted_recovery_conflict_identity_loss_and_dry_mode_do_not_write(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending) VALUES(?,?,?,?,?,1)",
                  ("alice/a1", "alice", 44, fleet_value(), NOW))
        writes_seen = []
        self.r.gh._kind = lambda owner: "app"
        self.r.gh.require_private_repo = lambda *args: None
        self.r.gh.get_variable = lambda *args: "externally-changed"
        self.r.gh.set_variable = lambda *args, **kwargs: writes_seen.append(args) or True
        self.db.put("apply", 1)
        self.r._start_cycle()
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(writes_seen, [])
        self.assertIn("blocked", self.db.one("SELECT recovery_status FROM managed_variables")["recovery_status"])
        self.r.gh.get_variable = lambda *args: fleet_value()
        self.db.x("UPDATE repos SET github_id=45 WHERE full_name='alice/a1'")
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(writes_seen, [])
        self.assertIn("identity", self.db.one("SELECT recovery_status FROM managed_variables")["recovery_status"])
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.put("apply", 0)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(writes_seen, [])

    def test_enabled_unverified_repo_reads_billing_without_routing(self):
        self.db.x("UPDATE repos SET workflow_verified=0 WHERE full_name='alice/a1'")
        self.g.usage["alice"] = {"usageItems": [item(quantity=350, repositoryName="a1")]}
        self.assertEqual(self.r.run(apply=True, repo_filter="alice/a1"), [])
        self.assertEqual(writes(self.g), [])
        self.assertIsNone(self.db.one("SELECT * FROM decisions WHERE repo='alice/a1'"))
        owner = self.db.one("SELECT used, remaining, usage_source, checked_at FROM owners WHERE login='alice'")
        self.assertEqual((owner["used"], owner["remaining"], owner["usage_source"]), (350, 1650, "exact"))
        self.assertIsNotNone(owner["checked_at"])

    def test_unverified_repo_records_failed_billing_read_without_routing(self):
        self.db.x("UPDATE repos SET workflow_verified=0 WHERE full_name='alice/a1'")
        with mock.patch.object(self.r, "_billing", return_value=(None, "billing usage unreadable")):
            self.assertEqual(self.r.run(apply=True, repo_filter="alice/a1"), [])
        self.assertEqual(self.db.one("SELECT fail_count FROM owners WHERE login='alice'")["fail_count"], 1)
        self.assertEqual(writes(self.g), [])

    def test_owner_filter_skips_others_and_does_not_rotate_turn(self):
        rows = self.r.run(apply=False, owner_filter="bob")
        self.assertEqual({r["owner"] for r in rows}, {"bob"})
        self.assertEqual(self.r._turn, 0)
        self.assertEqual(self.r.run(owner_filter="nobody"), [])
        self.r.run(apply=False)
        self.assertEqual(self.r._turn, 1)
        self.assertEqual(self.g.vars, {}, "dry run never writes")

    def test_ledger_disabled_clears_sync_marker(self):
        self.db.x("UPDATE owners SET ledger_synced_at=1")
        self.r.cfg["usage"] = {"enabled": False}
        self.r.run(apply=False)
        self.assertEqual({o["ledger_synced_at"] for o in self.db.q("SELECT * FROM owners")}, {None})

    def test_invalid_ledger_budget_disables_ledger(self):
        self.db.x("UPDATE owners SET ledger_synced_at=1")
        self.r.cfg["usage"] = {"max_requests_per_cycle": "many"}
        self.r.run(apply=False)
        self.assertEqual({o["ledger_synced_at"] for o in self.db.q("SELECT * FROM owners")}, {None})
        self.assertFalse([c for c in self.g.calls if "runs?created=" in c[1]], "no ledger requests")

    def test_ledger_github_error_clears_marker_but_exact_routing_continues(self):
        self.db.x("UPDATE owners SET ledger_synced_at=1")
        with mock.patch.object(self.r.ledger, "sync", side_effect=GHError(502)):
            rows = self.r.run(apply=True, owner_filter="alice")
        self.assertIsNone(self.db.one("SELECT ledger_synced_at FROM owners WHERE login='alice'")["ledger_synced_at"])
        self.assertEqual(rows[0]["target"], "fleet")
        self.assertEqual(self.g.vars["alice/a1"], fleet_value())

    def test_placement_requires_fresh_capacity_reading(self):
        self.r.cfg["placement"]["enabled"] = True
        self.assertFalse(self.r.pool_online())
        self.db.x("UPDATE machines SET capacity_checked_at=?", (NOW - 10_000,))
        self.assertFalse(self.r.pool_online())
        self.db.x("UPDATE machines SET capacity_checked_at=?", (NOW,))
        self.assertTrue(self.r.pool_online())
        # Without a usable machine, the router keeps hosted while allowance remains.
        self.db.x("UPDATE machines SET capacity_checked_at=NULL")
        self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(self.g.vars["alice/a1"], HOSTED)

    def test_can_apply_false_blocks_write_before_any_github_call(self):
        rows = self.r.run(apply=True, owner_filter="alice", can_apply=lambda: False)
        self.assertEqual(writes(self.g), [])
        self.assertIn("routing inputs changed before write", rows[0]["reason"])
        self.assertEqual(rows[0]["applied"], 0)
        self.assertEqual(self.db.one("SELECT ci_runner FROM repos WHERE full_name='alice/a1'")["ci_runner"], "")
        self.assertFalse([c for c in self.g.calls if "variables" in c[1]], "variable not even read")

    def test_repo_disabled_between_read_and_write_is_not_written(self):
        orig = self.r.gh.get_variable

        def racing(login, repo):
            value = orig(login, repo)
            self.db.x("UPDATE repos SET enabled=0 WHERE full_name=?", (repo,))
            return value
        with mock.patch.object(self.r.gh, "get_variable", side_effect=racing):
            rows = self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(writes(self.g), [])
        self.assertIn("changed before write", rows[0]["reason"])

    def _fake_clock(self):
        clock = [NOW]
        self.r.now = lambda: clock[0]
        return clock

    def test_cycle_past_write_deadline_starts_no_new_write(self):
        """A slow cycle must not start writes late enough to land after the documented drain wait."""
        add_repo(self.db, "alice/a2")
        clock = self._fake_clock()
        orig = self.r.gh.get_variable

        def slow(login, repo):
            value = orig(login, repo)
            clock[0] += 0.5 * self.r.cfg["router_interval_s"] + 1  # this read used up the cycle's write window
            return value
        with mock.patch.object(self.r.gh, "get_variable", side_effect=slow):
            rows = self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(writes(self.g), [], "no write starts once the deadline has passed")
        self.assertEqual(self.g.vars, {})
        self.assertTrue(all("write deadline passed" in r["reason"] and r["applied"] == 0 for r in rows), rows)
        # The next cycle gets a fresh deadline and makes the deferred writes.
        self.db.x("UPDATE machines SET probe_checked_at=?", (clock[0],))
        self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(self.g.vars, {"alice/a1": fleet_value(), "alice/a2": fleet_value()})

    def test_deadline_stops_writes_partway_through_a_cycle(self):
        add_repo(self.db, "alice/a2")
        clock = self._fake_clock()
        orig = self.r.gh.set_variable

        def slow_write(*args, **kwargs):
            result = orig(*args, **kwargs)
            clock[0] += 0.5 * self.r.cfg["router_interval_s"]
            return result
        with mock.patch.object(self.r.gh, "set_variable", side_effect=slow_write):
            self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(len(writes(self.g)), 1, "only the write started before the deadline ran")

    def _four_accounts_with_slow_billing(self):
        """Each billing read uses just over a third of the write window, so a cycle reaches only two writes."""
        for login in ("carol", "dave"):
            self.db.x("INSERT INTO owners(login,token_ok) VALUES(?,1)", (login,))
            add_repo(self.db, f"{login}/{login[0]}1")
            self.g.usage[login] = {"usageItems": [item(quantity=1900, repositoryName=f"{login[0]}1")]}
        clock = self._fake_clock()
        orig = self.r.gh.billing_usage
        order = []

        def slow(login, *args, **kwargs):
            order.append(login)
            clock[0] += 0.5 * self.r.cfg["router_interval_s"] / 3 + 1
            return orig(login, *args, **kwargs)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(self.r.gh, "billing_usage", side_effect=slow).start()
        return clock, order

    def test_routing_order_rotates_so_no_account_starves_behind_the_write_deadline(self):
        clock, _ = self._four_accounts_with_slow_billing()
        repos = {"alice/a1", "bob/b1", "carol/c1", "dave/d1"}
        first = self.r.run(apply=True)
        deferred = {r["repo"] for r in first if "write deadline passed" in r["reason"]}
        self.assertTrue(deferred, "the first cycle defers some accounts")
        for _ in range(3):
            clock[0] += self.r.cfg["router_interval_s"]
            self.db.x("UPDATE machines SET probe_checked_at=?", (clock[0],))
            self.r.run(apply=True)
        self.assertEqual(set(self.g.vars), repos, "every account got a routed write within four cycles")
        self.assertTrue(deferred <= set(self.g.vars), "accounts deferred by the deadline are written later")

    def test_filtered_runs_do_not_advance_routing_rotation(self):
        _, order = self._four_accounts_with_slow_billing()
        self.r.run(apply=False)
        self.assertEqual(order[0], "alice")
        self.r.run(apply=False, owner_filter="carol")
        self.r.run(apply=False, repo_filter="dave/d1")
        del order[:]
        self.r.run(apply=False)
        self.assertEqual(order[0], "bob", "filtered runs left the rotation where the last full run put it")

    def test_previews_do_not_advance_routing_rotation(self):
        _, order = self._four_accounts_with_slow_billing()
        self.r.run(apply=False)
        self.assertEqual(order[0], "alice")
        self.r.run(apply=False, rotate=False)
        self.r.run(apply=False, begin_preview=lambda: True)
        del order[:]
        self.r.run(apply=False)
        self.assertEqual(order[0], "bob", "previews left the rotation where the last scheduled run put it")

    def test_unchanged_repository_is_not_deferred_after_the_write_deadline(self):
        self.r.run(apply=True)
        self.assertEqual(self.g.vars, {"alice/a1": fleet_value(), "bob/b1": fleet_value()})
        self.g.vars["bob/b1"] = HOSTED
        before = len(writes(self.g))
        with mock.patch.object(self.r, "_deadline_passed", return_value=True):
            rows = {r["repo"]: r for r in self.r.run(apply=True)}
        self.assertNotIn("write deadline passed", rows["alice/a1"]["reason"])
        self.assertIn("write deadline passed", rows["bob/b1"]["reason"])
        self.assertEqual(len(writes(self.g)), before, "no write after the deadline")
        self.assertNotIn(("alice", "alice/a1"), self.r._deferred)

    def _next_cycle(self, clock):
        clock[0] += self.r.cfg["router_interval_s"]
        self.db.x("UPDATE machines SET probe_checked_at=?", (clock[0],))

    def test_estimate_account_gets_a_write_window_when_exact_routing_uses_the_deadline(self):
        """Two exact billing reads use more than the write window; estimate routing must still get a turn."""
        self.db.x("INSERT INTO owners(login,token_ok,usage_mode) VALUES('carol',1,'estimate')")
        add_repo(self.db, "carol/c1")
        clock = self._fake_clock()
        self.r.ledger.now = lambda: clock[0]
        orig = self.r.gh.billing_usage

        def slow(login, *args, **kwargs):
            clock[0] += 0.3 * self.r.cfg["router_interval_s"]
            self.db.x("UPDATE machines SET probe_checked_at=?", (clock[0],))  # the pool stays online
            return orig(login, *args, **kwargs)
        with mock.patch.object(self.r.gh, "billing_usage", side_effect=slow):
            first = self.r.run(apply=True)
            self.assertIn("write deadline passed", [r for r in first if r["owner"] == "carol"][0]["reason"])
            for _ in range(2):
                self._next_cycle(clock)
                self.r.run(apply=True)
        self.assertIn("carol/c1", self.g.vars, "the estimate account was written within three full cycles")
        self.assertEqual(set(self.g.vars), {"alice/a1", "bob/b1", "carol/c1"})

    def test_estimate_account_writes_when_its_own_ledger_collection_uses_the_write_window(self):
        """Collection alone takes longer than the write window every cycle; the estimate account must still write."""
        self.db.x("INSERT INTO owners(login,token_ok,usage_mode,allowance_minutes) VALUES('carol',1,'estimate',0)")
        add_repo(self.db, "carol/c1")
        clock = self._fake_clock()
        self.r.ledger.now = lambda: clock[0]
        fake = self.g

        def slow_collection(method, url, headers, body):
            if "/repos/carol/c1/actions/runs?created=" in url:
                clock[0] += 0.5 * self.r.cfg["router_interval_s"] + 10  # listing runs uses up the write window
                self.db.x("UPDATE machines SET probe_checked_at=?", (clock[0],))  # the pool stays online
            return fake(method, url, headers, body)
        self.r.gh.transport = slow_collection
        first = self.r.run(apply=True)
        self.assertIn("write deadline passed", [r for r in first if r["owner"] == "carol"][0]["reason"])
        self.assertNotIn("carol/c1", self.g.vars)
        # The service loop waits one router interval after a cycle ends before it starts the next one.
        self._next_cycle(clock)
        self.r.run(apply=True)
        self.assertEqual(self.g.vars.get("carol/c1"), fleet_value(),
                         "the estimate account was written within two cycles")

    def test_collection_ending_after_the_write_deadline_never_moves_back_to_hosted(self):
        """Known fail-safe limitation: each collection takes 350 s of a 600 s interval and usage is low.

        The scan finishes after the write deadline, and the service loop waits a full interval after the cycle ends,
        so by the next cycle that scan's cutoff is about 950 s old. Stale totals never authorize a hosted write, so
        the account stays on the pool. Relaxing this needs a collector that refreshes within the write window.
        """
        self.db.x("""INSERT INTO owners(login,token_ok,usage_mode,allowance_minutes,last_target)
                     VALUES('carol',1,'estimate',3000,'fleet')""")
        add_repo(self.db, "carol/c1")
        self.g.vars["carol/c1"] = fleet_value()
        clock = self._fake_clock()
        self.r.ledger.now = lambda: clock[0]
        interval = self.r.cfg["router_interval_s"]
        fake = self.g

        def slow_collection(method, url, headers, body):
            if "/repos/carol/c1/actions/runs?created=" in url:
                clock[0] += 350  # collection finishes 50 s after the write deadline
                self.db.x("UPDATE machines SET probe_checked_at=?", (clock[0],))  # the pool stays online
            return fake(method, url, headers, body)
        self.r.gh.transport = slow_collection
        self.assertEqual(interval, 600)
        for _ in range(4):
            started = clock[0]
            rows = self.r.run(apply=True, owner_filter="carol")
            self.assertEqual([(r["target"], r["applied"]) for r in rows], [("hosted", 0)])
            self.assertIn("write deadline passed", rows[0]["reason"])
            self.assertEqual(self.r._completed_scans["carol"].cutoff, started, "the cutoff is the cycle start")
            self._next_cycle(clock)  # the service loop waits one interval after the cycle ends
            self.assertGreater(clock[0] - started, interval + 300, "so the last scan is stale next cycle")
        self.assertEqual(writes(self.g), [], "no hosted write from stale totals")
        self.assertEqual(self.g.vars["carol/c1"], fleet_value())

    def test_reusing_completed_history_allows_fresh_hosted_write(self):
        self.db.x("""INSERT INTO owners(login,token_ok,usage_mode,allowance_minutes,last_target)
                     VALUES('carol',1,'estimate',3000,'fleet')""")
        add_repo(self.db, "carol/c1")
        self.db.x("UPDATE repos SET github_id=1 WHERE full_name='carol/c1'")
        self.g.repos["carol/c1"] = {"id": 1}
        self.g.vars["carol/c1"] = fleet_value()
        clock = self._fake_clock()
        self.r.ledger.now = lambda: clock[0]
        stable_boundary = int(NOW) // DAY * DAY - HISTORY_LOOKBACK
        ranges = []

        def collection_latency(method, url, headers, body):
            if "/repos/carol/c1/actions/runs?created=" in url:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                start, end = map(ts, query["created"][0].split(".."))
                ranges.append((start, end))
                clock[0] += 300 if end < stable_boundary else 50
            return self.g(method, url, headers, body)

        self.r.gh.transport = collection_latency
        first = self.r.run(apply=True, owner_filter="carol")
        self.assertIn("write deadline passed", first[0]["reason"])
        self.assertEqual(writes(self.g), [])
        self.assertEqual(len(ranges), 2)
        self.assertEqual(ranges[0][1] + 1, ranges[1][0])

        self._next_cycle(clock)
        started = clock[0]
        ranges.clear()
        second = self.r.run(apply=True, owner_filter="carol")
        self.assertEqual(ranges, [(stable_boundary, started)])
        self.assertEqual(clock[0] - started, 50)
        self.assertEqual([(r["target"], r["applied"]) for r in second], [("hosted", 1)])
        self.assertEqual(self.g.vars["carol/c1"], HOSTED)

    def test_collection_longer_than_the_write_window_does_not_block_other_accounts(self):
        """Carol's collection takes 350 s of a 600 s interval, so her writes are deferred every cycle.

        Deferred accounts go first, but an account whose last collection outlasted the write window must not, or its
        collection would use up the window and defer Alice's exact-billing write every cycle too.
        """
        self.db.x("DELETE FROM repos WHERE owner='bob'")
        self.db.x("""INSERT INTO owners(login,token_ok,usage_mode,allowance_minutes,last_target)
                     VALUES('carol',1,'estimate',3000,'fleet')""")
        add_repo(self.db, "carol/c1")
        self.g.vars["carol/c1"] = fleet_value()
        clock = self._fake_clock()
        self.r.ledger.now = lambda: clock[0]
        fake = self.g

        def slow_collection(method, url, headers, body):
            if "/repos/carol/c1/actions/runs?created=" in url:
                clock[0] += 350
                self.db.x("UPDATE machines SET probe_checked_at=?", (clock[0],))  # the pool stays online
            return fake(method, url, headers, body)
        self.r.gh.transport = slow_collection
        self.assertEqual(self.r.cfg["router_interval_s"], 600)
        alice_written = []
        for _ in range(10):
            self.g.vars.pop("alice/a1", None)  # CI_RUNNER is removed between cycles, so Alice needs a write
            self.g.calls.clear()
            self.r.run(apply=True)
            alice_written.append(any("/alice/a1/" in c[1] for c in writes(self.g)))
            self.assertFalse([c for c in writes(self.g) if "/carol/" in c[1]], "no write from Carol's stale totals")
            self._next_cycle(clock)
        self.assertTrue(all(alice_written), alice_written)
        self.assertEqual(self.g.vars["carol/c1"], fleet_value())

    def test_slow_collection_account_writes_its_cached_estimate_before_exact_routing(self):
        """Carol's collection takes 350 s, and reading Alice's two already-correct variables takes 320 s.

        Carol's sync stays after exact routing, but her write from the last completed scan must not: it is a short
        step, and behind Alice's reads it would be refused every cycle.
        """
        self.db.x("DELETE FROM repos WHERE owner='bob'")
        add_repo(self.db, "alice/a2")
        self.g.vars.update({"alice/a1": fleet_value(), "alice/a2": fleet_value()})
        self.db.x("""INSERT INTO owners(login,token_ok,usage_mode,allowance_minutes,last_target)
                     VALUES('carol',1,'estimate',0,'hosted')""")
        add_repo(self.db, "carol/c1")
        self.g.vars["carol/c1"] = HOSTED
        clock = self._fake_clock()
        self.r.ledger.now = lambda: clock[0]
        fake = self.g

        def slow(method, url, headers, body):
            if "/repos/carol/c1/actions/runs?created=" in url:
                clock[0] += 350
            elif method == "GET" and "/repos/alice/" in url and "/actions/variables/" in url:
                clock[0] += 160
            self.db.x("UPDATE machines SET probe_checked_at=?", (clock[0],))  # the pool stays online
            return fake(method, url, headers, body)
        self.r.gh.transport = slow
        self.assertEqual(self.r.cfg["router_interval_s"], 600)
        for _ in range(4):
            self.g.calls.clear()
            self.r.run(apply=True)
            self.assertFalse([c for c in writes(self.g) if "/alice/" in c[1]], "Alice's variables are correct")
            self._next_cycle(clock)
        self.assertEqual(self.g.vars["carol/c1"], fleet_value(), "Carol moved to the pool on her last scan")

    def _slow_carol(self, clock, seconds):
        """Carol is an estimate-mode account whose ledger collection takes `seconds` of fake time."""
        self.db.x("DELETE FROM repos WHERE owner='bob'")
        self.db.x("""INSERT INTO owners(login,token_ok,usage_mode,allowance_minutes,last_target)
                     VALUES('carol',1,'estimate',3000,'fleet')""")
        add_repo(self.db, "carol/c1")
        self.g.vars["carol/c1"] = fleet_value()
        self.r.ledger.now = lambda: clock[0]
        fake = self.g
        delay = {"s": seconds}

        def collection(method, url, headers, body):
            if "/repos/carol/c1/actions/runs?created=" in url:
                clock[0] += delay["s"]
                self.db.x("UPDATE machines SET probe_checked_at=?", (clock[0],))  # the pool stays online
            return fake(method, url, headers, body)
        self.r.gh.transport = collection
        return delay

    def test_sync_longer_than_the_write_window_raises_an_alert_and_metrics(self):
        """R1: the slow-scan condition is visible live, as an alert and as label-free Prometheus metrics."""
        clock = self._fake_clock()
        delay = self._slow_carol(clock, 350)
        notified = []
        self.r.notify = lambda *a: notified.append(a)
        sample = REGISTRY.get_sample_value
        slow_before = sample("cipool_router_ledger_sync_slow_total") or 0
        count_before = sample("cipool_router_ledger_sync_seconds_count") or 0
        self.r.run(apply=True)
        self.assertEqual(sample("cipool_router_write_window_seconds"), 300)
        self.assertEqual(sample("cipool_router_slow_sync_accounts"), 1)
        self.assertEqual(sample("cipool_router_ledger_sync_slow_total"), slow_before + 1)
        self.assertGreater(sample("cipool_router_ledger_sync_seconds_count"), count_before)
        alert = self.db.one("SELECT detail FROM alerts WHERE kind='ledger-sync-slow' AND resolved_at IS NULL")
        self.assertIn("carol: ledger sync took 350s, longer than the 300s write window", alert["detail"])
        self.assertEqual([a[:2] for a in notified if a[0] == "ledger-sync-slow"], [("ledger-sync-slow", "carol")])
        self.assertFalse(self.db.one("SELECT 1 FROM alerts WHERE kind='ledger-sync-slow' AND key<>'carol'"))

        self._next_cycle(clock)
        delay["s"] = 10  # collection is fast again
        self.r.run(apply=True)
        self.assertEqual(sample("cipool_router_slow_sync_accounts"), 0)
        self.assertFalse(self.db.one("SELECT 1 FROM alerts WHERE kind='ledger-sync-slow' AND resolved_at IS NULL"))

    def test_sync_with_an_exhausted_shared_budget_does_not_clear_the_slow_state(self):
        """An account reached after the shared request budget ran out returns at once; that is not a fast sync."""
        clock = self._fake_clock()
        self._slow_carol(clock, 350)
        self.r.run(apply=True)
        self.assertIn("carol", self.r._slow_sync)
        self._next_cycle(clock)
        from cipool import usage as usage_ledger

        class Empty(usage_ledger.RequestBudget):
            def __init__(self, cfg):
                super().__init__(cfg)
                self.remaining = 0
        with mock.patch.object(usage_ledger, "RequestBudget", Empty):
            self.r.run(apply=True)
        self.assertIn("carol", self.r._slow_sync)
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='ledger-sync-slow' AND key='carol' "
                                    "AND resolved_at IS NULL"))

    def test_slow_sync_alert_closes_when_the_account_is_removed(self):
        clock = self._fake_clock()
        self._slow_carol(clock, 350)
        self.r.run(apply=False)
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='ledger-sync-slow' AND resolved_at IS NULL"))
        self.db.x("DELETE FROM repos WHERE owner='carol'")
        self.db.x("DELETE FROM owners WHERE login='carol'")
        self._next_cycle(clock)
        self.r.run(apply=False, owner_filter="alice")  # a filtered run leaves other accounts' alerts alone
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='ledger-sync-slow' AND resolved_at IS NULL"))
        self.r.run(apply=False)
        self.assertFalse(self.db.one("SELECT 1 FROM alerts WHERE kind='ledger-sync-slow' AND resolved_at IS NULL"))
        self.assertEqual(REGISTRY.get_sample_value("cipool_router_slow_sync_accounts"), 0)

    def test_repository_deferred_by_the_deadline_goes_first_next_cycle(self):
        """Twelve repositories in stable order; the first ten use up the write window every cycle."""
        self.db.x("DELETE FROM repos WHERE owner='bob'")
        for n in range(2, 13):
            add_repo(self.db, f"alice/r{n:02d}")
        clock = self._fake_clock()
        orig = self.r.gh.get_variable

        def slow(login, repo):
            clock[0] += 0.5 * self.r.cfg["router_interval_s"] / 10.5
            return orig(login, repo)
        with mock.patch.object(self.r.gh, "get_variable", side_effect=slow):
            first = self.r.run(apply=True)
            deferred = [r["repo"] for r in first if "write deadline passed" in r["reason"]]
            self.assertEqual(deferred, ["alice/r11", "alice/r12"])
            self._next_cycle(clock)
            self.r.run(apply=True)
        self.assertIn("alice/r11", self.g.vars, "the deferred repository was written within two cycles")
        self.assertIn("alice/r12", self.g.vars)

    def test_deferred_repositories_are_written_in_first_deferred_order(self):
        """Five repositories need a write every cycle and only two writes fit before the deadline; none starves."""
        self.db.x("DELETE FROM repos WHERE owner='bob'")
        for n in range(2, 6):
            add_repo(self.db, f"alice/a{n}")
        repos = [f"alice/a{n}" for n in range(1, 6)]
        clock = self._fake_clock()
        orig = self.r.gh.get_variable

        def slow(login, repo):
            clock[0] += 0.5 * self.r.cfg["router_interval_s"] / 2.5  # the third read ends past the deadline
            return orig(login, repo)
        written = []
        with mock.patch.object(self.r.gh, "get_variable", side_effect=slow):
            for cycle in range(10):
                self.g.vars.clear()  # CI_RUNNER is removed between cycles, so every repository needs a write
                self.r.run(apply=True)
                written.append([c[1].split("/")[3] for c in writes(self.g)])
                self.g.calls.clear()
                if cycle == 2:
                    # a5 was deferred in cycle 0 and again in cycle 1, before a1 and a2 were.
                    self.assertEqual(written[2], ["a5", "a1"], "the earlier-deferred repository goes first")
                self._next_cycle(clock)
        repos = [r.split("/")[1] for r in repos]
        self.assertTrue(all(len(w) == 2 for w in written), written)
        window = -(-len(repos) // 2) + 1
        for start in range(len(written) - window + 1):
            seen = {repo for w in written[start:start + window] for repo in w}
            self.assertEqual(seen, set(repos), f"cycles {start}-{start + window - 1}: {written}")

    def test_repo_disabled_during_patch_is_not_created_by_post(self):
        """The PATCH 404 -> POST fallback must recheck the repository, not reuse the earlier observation."""
        fake = self.g

        def transport(method, url, headers, body):
            if method == "PATCH" and "/actions/variables/" in url:
                # The operator disables the repository and deletes CI_RUNNER while the PATCH is in flight.
                fake.calls.append((method, url.replace("https://api.github.com", "")))
                self.db.x("UPDATE repos SET enabled=0 WHERE full_name='alice/a1'")
                return 404, {}, b'{"message": "Not Found"}'
            return fake(method, url, headers, body)
        self.r.gh.transport = transport
        rows = self.r.run(apply=True, owner_filter="alice")
        self.assertEqual([c[0] for c in writes(self.g)], ["PATCH"], "no POST after the repository was disabled")
        self.assertNotIn("alice/a1", self.g.vars)
        self.assertIn("changed before write", rows[0]["reason"])
        self.assertEqual(rows[0]["applied"], 0)
        self.assertEqual(self.db.one("SELECT ci_runner FROM repos WHERE full_name='alice/a1'")["ci_runner"], "")

    def test_patch_404_after_write_deadline_does_not_post(self):
        """The deadline passes while the PATCH is in flight; the 404 fallback must defer rather than POST."""
        clock = self._fake_clock()
        fake = self.g

        def transport(method, url, headers, body):
            if method == "PATCH" and "/actions/variables/" in url:
                fake.calls.append((method, url.replace("https://api.github.com", "")))
                clock[0] += 0.5 * self.r.cfg["router_interval_s"] + 1  # this PATCH uses up the write window
                return 404, {}, b'{"message": "Not Found"}'
            return fake(method, url, headers, body)
        self.r.gh.transport = transport
        rows = self.r.run(apply=True, owner_filter="alice")
        self.assertEqual([c[0] for c in writes(self.g)], ["PATCH"], "no POST after the write deadline")
        self.assertNotIn("alice/a1", self.g.vars)
        self.assertIn("write deadline passed", rows[0]["reason"])

    def test_dry_mode_between_read_and_write_is_not_written(self):
        live = [True]
        orig = self.r.gh.get_variable

        def racing(login, repo):
            value = orig(login, repo)
            live[0] = False  # the owner runs `cipool mode dry` while the variable is being read
            return value
        with mock.patch.object(self.r.gh, "get_variable", side_effect=racing):
            rows = self.r.run(apply=True, owner_filter="alice", can_apply=lambda: live[0])
        self.assertEqual(writes(self.g), [])
        self.assertIn("changed before write", rows[0]["reason"])
        self.assertEqual(self.db.one("SELECT ci_runner FROM repos WHERE full_name='alice/a1'")["ci_runner"], "")

    def test_calibration_skipped_when_unknown_minutes_appear_between_summaries(self):
        # Race: an unidentified job lands after the scan summary but before calibration reads.
        orig = self.r.ledger.summary
        calls = []

        def summary(login, **kw):
            out = orig(login, **kw)
            calls.append(kw)
            if kw.get("through") is not None and len([c for c in calls if c.get("through") is not None]) == 1:
                self.db.x("""INSERT INTO usage_jobs(job_id,run_id,run_attempt,owner,repo,kind,minutes,completed_at)
                             VALUES(1,1,1,'alice','alice/a1','unknown',5,?)""", (NOW,))
            return out
        with mock.patch.object(self.r.ledger, "summary", side_effect=summary):
            self.r.run(apply=False, owner_filter="alice")
        self.assertIsNone(self.db.one("SELECT * FROM usage_calibration WHERE owner='alice'"))
        self.assertNotIn("alice", self.r._billing_samples, "sample consumed by covering scan")


if __name__ == "__main__":
    unittest.main()
