"""SIMULATED: router branches driven through the fake GitHub transport. No network."""
import datetime
import json
import threading
import time
import unittest
import urllib.parse
from unittest import mock

from prometheus_client import REGISTRY

from cipool.github import GHError, ts
from cipool.router import HOSTED, QuotaUsage, Router, RoutingObservation, fleet_value, hosted_minutes
from cipool.server import apply_change
from cipool.usage import DAY, HISTORY_LOOKBACK
from cipool.usage import CompletedScan
from test_cipool import NOW, add_machine, add_repo, make_engine, queue_job

PERIOD = datetime.datetime.fromtimestamp(NOW, datetime.timezone.utc)
BASELINE = "2026-01-01T00:00:00Z"  # updated_at the fake GitHub reports unless a test changes it


def item(**kw):
    return {"product": "Actions", "sku": "Actions Linux", "unitType": "Minutes", "quantity": 10, **kw}


def writes(g):
    return [c for c in g.calls if c[0] in ("PATCH", "POST") and "variables" in c[1]]


class FakeApp:
    """Stands in for the approved GitHub App; tokens are synthetic."""

    def __init__(self):
        self.token, self.on_mint = True, None

    def configured(self):
        return True

    def installation_token(self, owner):
        if self.on_mint:
            self.on_mint()
        return None if self.token is None else f"app-{owner}"

    def invalidate_installation(self, owner):
        pass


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

    # --- hosted recovery (SIMULATED: fake transport and fake App; no network) ----------------------------------
    def _recovery(self, value=None, github_id=44, repo="alice/a1"):
        """A pending recovery for repo, an App credential, and a transport whose requests tests can intercept."""
        self.db.x("UPDATE repos SET github_id=? WHERE full_name=?", (github_id, repo))
        self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending,"
                  "baseline_updated_at) VALUES(?,?,?,?,?,1,?)",
                  (repo, repo.split("/")[0], github_id, fleet_value(), NOW, BASELINE))
        self.db.put("apply", 1)
        self.g.repos[repo] = {"id": github_id}
        self.g.vars[repo] = fleet_value() if value is None else value
        self.app = FakeApp()
        self.r.gh.tokens.app = self.app
        self._hook_transport()
        self.r._start_cycle()

    def _hook_transport(self):
        """Hooks see (method, path, headers) before the fake GitHub answers and may return a response instead."""
        self.hooks, self.sent, self.updated_at = [], [], {}

        def transport(method, url, headers, body):
            path = url.replace("https://api.github.com", "")
            self.sent.append((method, path, headers.get("Authorization")))
            for hook in list(self.hooks):
                response = hook(method, path)
                if response is not None:
                    return response
            status, rh, raw = self.g(method, url, headers, body)
            if method == "GET" and "/actions/variables/" in path and status == 200:
                data = json.loads(raw)
                data["updated_at"] = self.updated_at.get(path, "2026-01-01T00:00:00Z")
                raw = json.dumps(data).encode()
            return status, rh, raw

        self.r.gh.transport = transport

    def _count(self, method, fragment):
        return len([c for c in self.sent if c[0] == method and fragment in c[1]])

    def _status(self, repo="alice/a1"):
        return self.db.one("SELECT recovery_pending,recovery_status FROM managed_variables WHERE repo=?", (repo,))

    def test_hosted_recovery_requires_exact_managed_value_and_identity(self):
        self._recovery()
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self.g.vars["alice/a1"], HOSTED)
        self.assertEqual(self._count("PATCH", "/variables/CI_RUNNER"), 1)
        self.assertEqual(self._count("POST", "/variables"), 0, "recovery never creates the variable")
        self.assertIsNone(self.db.one("SELECT * FROM managed_variables WHERE repo='alice/a1'"))

    def test_hosted_recovery_completes_if_a_retry_already_observes_hosted(self):
        self._recovery(value=HOSTED)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertIsNone(self.db.one("SELECT * FROM managed_variables WHERE repo='alice/a1'"))
        self.assertEqual(self.db.one("SELECT ci_runner FROM repos WHERE full_name='alice/a1'")["ci_runner"], HOSTED)

    def test_hosted_recovery_rechecks_admission_after_credential_resolution(self):
        self._recovery()
        self.app.on_mint = lambda: self.db.put("apply", 0)  # Mode changes while the App token is minted.
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertEqual(self._status()["recovery_pending"], 1)

    def test_hosted_recovery_refuses_write_when_repository_is_replaced_during_read(self):
        self._recovery()

        def replace_during_read(method, path):
            if method == "GET" and path.endswith("/variables/CI_RUNNER"):
                self.db.x("UPDATE repos SET github_id=45 WHERE full_name='alice/a1'")

        self.hooks.append(replace_during_read)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertEqual(self.g.vars["alice/a1"], fleet_value())
        self.assertEqual(self._status()["recovery_pending"], 1)
        self.assertIn("identity", self._status()["recovery_status"])

    def _clock(self):
        clock = [NOW]
        self.r.now = lambda: clock[0]
        self.r._start_cycle()
        return clock

    def _advance(self, clock, method, fragment, seconds):
        def hook(m, path):
            if m == method and path.endswith(fragment):
                clock[0] += seconds
        self.hooks.append(hook)

    def test_hosted_recovery_leaves_time_for_normal_routing(self):
        self._recovery()
        clock = self._clock()
        self._advance(clock, "GET", "/repos/alice/a1", 235)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertLess(clock[0], self.r._write_deadline)

    def test_slow_successful_reads_can_reach_recovery_write(self):
        self._recovery()
        clock = self._clock()
        self._advance(clock, "GET", "/repos/alice/a1", 30)
        self._advance(clock, "GET", "/variables/CI_RUNNER", 25)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 1)
        self.assertEqual(self.g.vars["alice/a1"], HOSTED)

    def test_slow_first_app_resolution_retries_with_cached_token_next_cycle(self):
        self._recovery()
        self.r.cfg["router_interval_s"] = 400
        clock = self._clock()
        mints = [0]

        def slow_first_mint():
            mints[0] += 1
            if mints[0] == 1:
                clock[0] += 120  # Initial installation lookup and token mint; the App caches the token.

        self.app.on_mint = slow_first_mint
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertIsNotNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))
        self.r._start_cycle()
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 1)

    def test_slow_recovery_rotates_to_later_repositories_next_cycle(self):
        add_repo(self.db, "alice/a2")
        self._recovery()
        self.db.x("UPDATE repos SET github_id=45 WHERE full_name='alice/a2'")
        self.db.x("""INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending,
                                                    baseline_updated_at)
                     VALUES('alice/a2','alice',45,?,?,1,?)""", (fleet_value(), NOW, BASELINE))
        self.g.repos["alice/a2"] = {"id": 45}
        self.g.vars["alice/a2"] = fleet_value()
        clock = self._clock()
        self._advance(clock, "GET", "/repos/alice/a1", 241)
        self.r._recover_hosted(True, "alice", None, None)
        self.assertEqual(self.db.get("hosted_recovery_cursor"), "alice/a1")
        self.assertEqual(self._count("PATCH", "variables"), 0)
        clock[0] = NOW + 100
        self.r._start_cycle()
        self.r._recover_hosted(True, "alice", None, None)
        patched = [c[1] for c in self.sent if c[0] == "PATCH"]
        self.assertTrue(patched and "alice/a2" in patched[0], patched)

    def test_hosted_recovery_conflict_identity_loss_and_dry_mode_do_not_write(self):
        self._recovery(value="externally-changed")
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertIn("blocked", self._status()["recovery_status"])
        self.g.vars["alice/a1"] = fleet_value()
        self.db.x("UPDATE repos SET github_id=45 WHERE full_name='alice/a1'")
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertIn("identity", self._status()["recovery_status"])
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.put("apply", 0)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)

    def test_f5_intervening_edit_before_patch_is_never_overwritten(self):
        """A maintainer edit after the first read is caught by the re-read just before the PATCH leaves."""
        self._recovery()
        reads = [0]

        def maintainer_edits_after_first_read(method, path):
            if method == "GET" and path.endswith("/variables/CI_RUNNER"):
                reads[0] += 1
                if reads[0] == 2:
                    self.g.vars["alice/a1"] = '"maintainer-choice"'

        self.hooks.append(maintainer_edits_after_first_read)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertEqual(self.g.vars["alice/a1"], '"maintainer-choice"')
        self.assertIn("will not overwrite", self._status()["recovery_status"])
        self.assertEqual(self._status()["recovery_pending"], 1)

    def test_f5_same_value_rewritten_after_first_read_is_not_overwritten(self):
        """An external write that restores the same value still changes updated_at, which refuses the PATCH."""
        self._recovery()
        path = "/repos/alice/a1/actions/variables/CI_RUNNER"
        reads = [0]

        def rewrite(method, p):
            if method == "GET" and p == path:
                reads[0] += 1
                if reads[0] == 2:
                    self.updated_at[path] = "2026-01-02T00:00:00Z"

        self.hooks.append(rewrite)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertIn("blocked", self._status()["recovery_status"])

    def test_f5_hosted_set_by_maintainer_before_patch_completes_without_write(self):
        self._recovery()
        reads = [0]

        def maintainer_restores(method, path):
            if method == "GET" and path.endswith("/variables/CI_RUNNER"):
                reads[0] += 1
                if reads[0] == 2:
                    self.g.vars["alice/a1"] = HOSTED

        self.hooks.append(maintainer_restores)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertIsNone(self.db.one("SELECT * FROM managed_variables WHERE repo='alice/a1'"))

    def _block_on(self, method, fragment):
        release = threading.Event()
        self.addCleanup(release.set)

        def hook(m, path):
            if m == method and path.endswith(fragment):
                release.wait(10)
        self.hooks.append(hook)
        return release

    def test_f11_hung_recovery_read_is_cut_off_at_the_recovery_budget(self):
        self._recovery()
        self.r.cfg["router_interval_s"] = 1.0  # Write window 0.5 s; recovery budget 0.2 s of real time here.
        self.r._start_cycle()
        self._block_on("GET", "/variables/CI_RUNNER")
        started = time.monotonic()
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0, "recovery must not hold the cycle past its budget")
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertEqual(self._status()["recovery_pending"], 1)

    def test_f11_patch_cut_off_after_sending_is_reported_ambiguous_and_reread(self):
        self._recovery()
        self.r.cfg["router_interval_s"] = 1.0
        self.r._start_cycle()
        release = self._block_on("PATCH", "/variables/CI_RUNNER")
        started = time.monotonic()
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertIn("outcome is unknown", self._status()["recovery_status"])
        self.assertEqual(self._status()["recovery_pending"], 1)
        release.set()
        # The abandoned PATCH lands later in the fake GitHub, then clears its unsettled-write fence.
        self.assertTrue(self._wait_for(lambda: self.g.vars["alice/a1"] == HOSTED
                                       and not self.db.one("SELECT 1 FROM recovery_write_fences")))
        self.hooks.clear()
        self.r.cfg["router_interval_s"] = 600
        self.r._start_cycle()
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertIsNone(self.db.one("SELECT * FROM managed_variables WHERE repo='alice/a1'"))
        self.assertEqual(self._count("PATCH", "variables"), 1, "the re-read found hosted; no second write")

    def test_f14_recovery_uses_only_the_app_credential(self):
        self._recovery()  # FakeTokens supplies a PAT for ordinary routing.
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        recovery = [auth for method, path, auth in self.sent]
        self.assertTrue(recovery)
        self.assertEqual(set(recovery), {"Bearer app-alice"}, "every recovery request, including the PATCH, is App-only")

    def test_f14_unavailable_app_keeps_recovery_pending_without_pat_fallback(self):
        self._recovery()
        self.app.token = None  # The App cannot mint a token; a valid PAT is available.
        self.assertEqual(self.r.gh.tokens.kind("alice"), "pat")
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertFalse([c for c in self.sent if c[2] == "Bearer tok-alice"], "no request with the PAT")
        self.assertEqual(self._status()["recovery_pending"], 1)
        self.assertIn("App credential unavailable", self._status()["recovery_status"])

    def test_f15_variable_deleted_before_patch_is_blocked_and_never_created(self):
        self._recovery()
        self.hooks.append(lambda method, path: (404, {}, b'{"message":"Not Found"}')
                          if method == "PATCH" else None)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("POST", "variables"), 0)
        self.assertEqual(self._status()["recovery_pending"], 1)
        self.assertIn("no longer exists", self._status()["recovery_status"])
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='hosted-recovery' AND resolved_at IS NULL"))

    def test_f16_repository_replaced_just_before_patch_is_not_written(self):
        self._recovery()
        reads = [0]

        def transfer(method, path):
            if method == "GET" and path == "/repos/alice/a1":
                reads[0] += 1
                if reads[0] == 2:  # The re-read just before the PATCH sees a different repository ID.
                    self.g.repos["alice/a1"] = {"id": 99}

        self.hooks.append(transfer)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertIn("identity", self._status()["recovery_status"])

    def test_f16_repository_replaced_around_patch_is_ambiguous_and_blocked(self):
        self._recovery()

        def transfer_during_patch(method, path):
            if method == "PATCH":
                self.g.repos["alice/a1"] = {"id": 99}

        self.hooks.append(transfer_during_patch)
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 1)
        status = self._status()
        self.assertEqual(status["recovery_pending"], 1)
        self.assertIn("ambiguous", status["recovery_status"])

    # --- first managed write intents (F9) and restore during a write (F6), SIMULATED -------------------------
    def _intent(self, repo="alice/a1"):
        return self.db.one("SELECT state,restore_requested FROM routing_write_intents WHERE repo=?", (repo,))

    def test_f9_confirmed_write_is_recorded_without_leftover_intent(self):
        self._hook_transport()
        self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(self.db.one("SELECT value FROM managed_variables WHERE repo='alice/a1'")["value"],
                         fleet_value())
        self.assertIsNone(self._intent())

    def test_f9_lost_connection_keeps_ambiguous_intent_not_ownership(self):
        self._hook_transport()

        def lost(method, path):
            if method == "PATCH":
                self.g.vars["alice/a1"] = fleet_value()  # GitHub applied it, but the response was lost.
                raise GHError(0, "GitHub connection failed")

        self.hooks.append(lost)
        self.r.run(apply=True, owner_filter="alice")
        self.assertIsNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))
        self.assertEqual(self._intent()["state"], "ambiguous")
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='routing-write-ambiguous' AND key='alice/a1'"))
        # The matching value is not ownership evidence: later cycles do not record a managed write for it.
        self.hooks.clear()
        self.db.x("UPDATE repos SET ci_runner='' WHERE full_name='alice/a1'")
        self.r.run(apply=True, owner_filter="alice")
        self.assertIsNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))
        self.assertEqual(self._intent()["state"], "ambiguous")
        error = apply_change(self.db, "repo", {"full_name": "alice/a1", "restore_hosted": True})
        self.assertIn("unknown outcome", error)

    def test_f9_controller_exit_after_send_is_reconciled_as_ambiguous_on_restart(self):
        self._hook_transport()

        def exits_after_send(method, path):
            if method == "PATCH":
                self.g.vars["alice/a1"] = fleet_value()
                raise KeyboardInterrupt  # The controller stops before it records the outcome.

        self.hooks.append(exits_after_send)
        with self.assertRaises(KeyboardInterrupt):
            self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(self._intent()["state"], "sending")
        self.hooks.clear()
        restarted = Router(self.db, self.r.gh, self.r.cfg, now=lambda: NOW)
        restarted.run(apply=True, owner_filter="alice")
        self.assertEqual(self._intent()["state"], "ambiguous")
        self.assertIsNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))

    def test_f9_rejected_write_keeps_earlier_ambiguity_and_later_confirmed_write_clears_it(self):
        self._hook_transport()
        self.db.x("""INSERT INTO routing_write_intents(repo,owner,github_id,value,started_at,state)
                     VALUES('alice/a1','alice',NULL,'"old"',1,'ambiguous')""")
        self.db.raise_alert("routing-write-ambiguous", "alice/a1", "synthetic")
        self.hooks.append(lambda method, path: (422, {}, b"{}") if method == "PATCH" else None)
        self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(self._intent(), {"state": "ambiguous", "restore_requested": 0},
                         "a rejected write sent nothing, but the earlier ambiguous write stays recorded")
        self.hooks.clear()
        self.r.run(apply=True, owner_filter="alice")
        self.assertIsNotNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))
        self.assertIsNone(self.db.one(
            "SELECT 1 FROM alerts WHERE kind='routing-write-ambiguous' AND key='alice/a1' AND resolved_at IS NULL"))

    def test_f6_restore_during_in_flight_first_write_queues_recovery(self):
        self._hook_transport()
        results = []

        def restore_while_patch_in_flight(method, path):
            if method == "PATCH":
                results.append(apply_change(self.db, "repo", {"full_name": "alice/a1", "restore_hosted": True}))

        self.hooks.append(restore_while_patch_in_flight)
        self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(results, [None], "the restore is queued, not refused")
        self.assertEqual(self.db.one("SELECT enabled FROM repos WHERE full_name='alice/a1'")["enabled"], 0)
        self.assertEqual(self._status(), {"recovery_pending": 1, "recovery_status": "pending"})
        self.assertIsNone(self._intent())

    def test_f6_restore_before_send_refuses_write_and_alerts_for_manual_restore(self):
        self._hook_transport()
        results = []
        original = self.r._begin_write_intent

        def begin_then_restore(*args):
            original(*args)  # The intent is persisted; the owner restores before the write is sent.
            results.append(apply_change(self.db, "repo", {"full_name": "alice/a1", "restore_hosted": True}))

        with mock.patch.object(self.r, "_begin_write_intent", side_effect=begin_then_restore):
            self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(results, [None])
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertIsNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))
        self.assertIsNone(self._intent())
        alert = self.db.one("SELECT detail FROM alerts WHERE kind='hosted-recovery' AND key='alice/a1'")
        self.assertIn("was not sent", alert["detail"])
        self.assertTrue(self.db.one("SELECT 1 FROM manual_recoveries WHERE repo='alice/a1'"),
                        "Confirm hosted can clear the restore after a manual fix")

    def test_f13_confirm_hosted_clears_recovery_by_reading_without_readmitting(self):
        self._recovery(value=HOSTED)
        self.db.x("UPDATE repos SET enabled=0, workflow_verified=0 WHERE full_name='alice/a1'")
        self.r.gh.tokens.app = None  # PAT-only owner: automatic recovery would refuse.
        self.assertIsNone(self.r.confirm_hosted("alice/a1"))
        self.assertEqual([c[0] for c in self.sent], ["GET", "GET", "GET"], "read-only")
        self.assertEqual({c[2] for c in self.sent}, {"Bearer tok-alice"})
        self.assertIsNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))
        self.assertEqual(self.db.one("SELECT enabled,workflow_verified FROM repos WHERE full_name='alice/a1'"),
                         {"enabled": 0, "workflow_verified": 0})

    def test_f13_confirm_hosted_refuses_unless_github_reads_hosted(self):
        self._recovery()
        self.assertIn("not the JSON string", self.r.confirm_hosted("alice/a1"))
        self.assertEqual(self._status()["recovery_pending"], 1)
        self.g.vars["alice/a1"] = HOSTED
        self.g.repos["alice/a1"] = {"id": 99}
        self.assertIn("different repository", self.r.confirm_hosted("alice/a1"))
        self.assertEqual(self._status()["recovery_pending"], 1)
        self.assertEqual(self._count("PATCH", "variables") + self._count("POST", "variables"), 0)
        self.assertIn("no pending", self.r.confirm_hosted("bob/b1"))
        with self.db.operation("router"):
            self.assertIn("routing cycle is running", self.r.confirm_hosted("alice/a1"))

    # --- review findings F-B..F-G (SIMULATED: fake transport and fake App; no network) ------------------------
    def test_fb_restore_without_cipool_write_records_manual_recovery_that_confirm_hosted_accepts(self):
        """A repository already on fleet before upgrade has no CIPool write; the restore must still be confirmable."""
        self.db.x("UPDATE repos SET github_id=44, ci_runner=? WHERE full_name='alice/a1'", (fleet_value(),))
        self.g.repos["alice/a1"] = {"id": 44}
        self.g.vars["alice/a1"] = fleet_value()
        message = apply_change(self.db, "repo", {"full_name": "alice/a1", "restore_hosted": True})
        self.assertIn("Confirm hosted", message)
        self.assertEqual(self.db.one("SELECT owner,github_id FROM manual_recoveries WHERE repo='alice/a1'"),
                         {"owner": "alice", "github_id": 44})
        self.assertIsNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"), "not ownership")
        self.db.put("apply", 1)
        self.r.gh.tokens.app = FakeApp()
        self._hook_transport()
        self.r._start_cycle()
        self.r._recover_hosted(True, None, None, None)
        self.assertEqual(self._count("PATCH", "variables"), 0, "a manual recovery never writes automatically")
        self.assertIn("not the JSON string", self.r.confirm_hosted("alice/a1"))
        self.g.vars["alice/a1"] = HOSTED  # The operator restores it in GitHub.
        self.assertIsNone(self.r.confirm_hosted("alice/a1"))
        self.assertIsNone(self.db.one("SELECT 1 FROM manual_recoveries WHERE repo='alice/a1'"))
        self.assertEqual(self.db.one("SELECT ci_runner,enabled FROM repos WHERE full_name='alice/a1'"),
                         {"ci_runner": HOSTED, "enabled": 0})

    def test_fb_manual_recovery_bound_to_a_replaced_repository_is_not_confirmed(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        apply_change(self.db, "repo", {"full_name": "alice/a1", "restore_hosted": True})
        self.db.x("UPDATE repos SET github_id=45 WHERE full_name='alice/a1'")
        self.g.repos["alice/a1"] = {"id": 45}
        self.g.vars["alice/a1"] = HOSTED
        self.assertIn("refresh inventory", self.r.confirm_hosted("alice/a1"))
        self.assertTrue(self.db.one("SELECT 1 FROM manual_recoveries WHERE repo='alice/a1'"))

    def test_confirm_hosted_refuses_a_replacement_the_operator_did_not_review(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.db.x("""INSERT INTO manual_recoveries(repo,owner,github_id,requested_at,reason)
                     VALUES('alice/a1','alice',44,0,'manual')""")
        self.assertIn("changed in inventory", self.r.confirm_hosted("alice/a1", expected=99, check_expected=True))
        self.assertTrue(self.db.one("SELECT 1 FROM manual_recoveries WHERE repo='alice/a1'"))

    def test_confirm_hosted_waits_out_a_recently_sent_ordinary_write(self):
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.r.now = lambda: 1000.0
        self.db.x("""INSERT INTO routing_write_intents(repo,owner,github_id,value,started_at,state)
                     VALUES('alice/a1','alice',44,?,?,'ambiguous')""", (fleet_value(), 1000.0 - 60))
        self.g.repos["alice/a1"] = {"id": 44}
        self.g.vars["alice/a1"] = HOSTED
        self.assertIn("may still reach GitHub", self.r.confirm_hosted("alice/a1"))
        # The intent stays: confirmation did not clear it.
        self.assertTrue(self.db.one("SELECT 1 FROM routing_write_intents WHERE repo='alice/a1'"))
        # After the grace period the same confirmation clears it.
        self.r.now = lambda: 1000.0 + 3600
        self.assertIsNone(self.r.confirm_hosted("alice/a1"))
        self.assertIsNone(self.db.one("SELECT 1 FROM routing_write_intents WHERE repo='alice/a1'"))

    def test_fc_confirmed_routing_write_records_no_ownership_baseline(self):
        # A read-back cannot prove that a revision is CIPool's, so no baseline is stored and recovery stays manual.
        self._hook_transport()
        self.updated_at["/repos/alice/a1/actions/variables/CI_RUNNER"] = "2026-03-04T05:06:07Z"
        self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(self.db.one("SELECT value,baseline_updated_at FROM managed_variables WHERE repo='alice/a1'"),
                         {"value": fleet_value(), "baseline_updated_at": None})

    def test_fc_failed_baseline_read_leaves_no_baseline(self):
        self._hook_transport()
        writes_seen = []

        def fail_read_after_write(method, path):
            if method == "PATCH":
                writes_seen.append(path)
            elif writes_seen and method == "GET" and path.endswith("/variables/CI_RUNNER"):
                return 502, {}, b"{}"

        self.hooks.append(fail_read_after_write)
        self.r.run(apply=True, owner_filter="alice")
        row = self.db.one("SELECT value,baseline_updated_at FROM managed_variables WHERE repo='alice/a1'")
        self.assertEqual(row, {"value": fleet_value(), "baseline_updated_at": None})

    def test_fc_operator_edit_restoring_same_text_blocks_automatic_recovery(self):
        """Text matches CIPool's write, but updated_at shows an operator changed CI_RUNNER and restored it."""
        self._recovery()
        self.updated_at["/repos/alice/a1/actions/variables/CI_RUNNER"] = "2026-02-01T00:00:00Z"
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertEqual(self.g.vars["alice/a1"], fleet_value())
        self.assertIn("updated_at differs", self._status()["recovery_status"])
        self.assertEqual(self._status()["recovery_pending"], 1)
        self.g.vars["alice/a1"] = HOSTED
        self.assertIsNone(self.r.confirm_hosted("alice/a1"), "manual confirmation still works")

    def test_fc_missing_baseline_never_writes_automatically(self):
        self._recovery()
        self.db.x("UPDATE managed_variables SET baseline_updated_at=NULL WHERE repo='alice/a1'")
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertIn("no ownership baseline", self._status()["recovery_status"])

    def _wait_for(self, condition):
        for _ in range(300):
            if condition():
                return True
            time.sleep(0.01)
        return False

    def test_fd_abandoned_patch_fences_readmission_restore_and_confirmation_until_it_finishes(self):
        self._recovery()
        self.db.x("UPDATE repos SET enabled=0, workflow_verified=0 WHERE full_name='alice/a1'")
        self.r.cfg["router_interval_s"] = 1.0
        self.r._start_cycle()
        release = self._block_on("PATCH", "/variables/CI_RUNNER")
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertIn("outcome is unknown", self._status()["recovery_status"])
        self.assertTrue(self.db.one("SELECT 1 FROM recovery_write_fences WHERE repo='alice/a1'"))
        readmit = {"full_name": "alice/a1", "enabled": True, "workflow_verified": True}
        self.assertIn("still be in flight", apply_change(self.db, "repo", readmit))
        self.assertIn("still be in flight",
                      apply_change(self.db, "repo", {"full_name": "alice/a1", "restore_hosted": True}))
        self.assertIn("still be in flight", self.r.confirm_hosted("alice/a1"))
        self.assertEqual(self.db.one("SELECT enabled FROM repos WHERE full_name='alice/a1'")["enabled"], 0)
        self.assertEqual(self._status()["recovery_pending"], 1)
        # A later cycle in this process sees the request still running: no second PATCH, fence kept.
        self.r._start_cycle()
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertEqual(self._count("PATCH", "variables"), 1)
        self.assertIn("still be in flight", self._status()["recovery_status"])
        release.set()
        self.assertTrue(self._wait_for(lambda: not self.db.one("SELECT 1 FROM recovery_write_fences")))
        self.hooks.clear()
        self.r.cfg["router_interval_s"] = 600
        self.r._start_cycle()
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertIsNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))
        self.assertIsNone(apply_change(self.db, "repo", readmit))

    def test_fd_deadline_before_send_sets_no_fence(self):
        self._recovery()
        self.r.cfg["router_interval_s"] = 1.0
        self.r._start_cycle()
        reads, release = [0], threading.Event()
        self.addCleanup(release.set)

        def stall_guard_read(method, path):
            if method == "GET" and path.endswith("/variables/CI_RUNNER"):
                reads[0] += 1
                if reads[0] == 2:  # The re-read inside the pre-send guard outlasts the recovery budget.
                    release.wait(10)

        self.hooks.append(stall_guard_read)
        guard_done = threading.Event()
        original = self.r._close_fence

        def close_fence(*args):
            original(*args)
            guard_done.set()

        self.r._close_fence = close_fence
        self.r._recover_hosted(True, "alice", "alice/a1", None)
        self.assertIsNone(self.db.one("SELECT 1 FROM recovery_write_fences"))
        release.set()
        self.assertTrue(guard_done.wait(5), "the abandoned request finished; its closed gate refused the send")
        self.assertEqual(self._count("PATCH", "variables"), 0)
        self.assertIsNone(self.db.one("SELECT 1 FROM recovery_write_fences"))
        self.assertIsNone(apply_change(self.db, "repo", {"full_name": "alice/a1", "workflow_verified": True}))

    def test_fd_fence_left_by_a_stopped_process_is_cleared_by_the_next_cycle(self):
        self._recovery()
        import os
        for process in (f"{os.getpid()}:earlier-boot", "2147483646:gone"):
            self.db.x("INSERT INTO recovery_write_fences(repo,process,attempt,opened_at) VALUES('alice/a1',?,?,1)",
                      (process, "synthetic"))
            self.assertIn("still be in flight",
                          apply_change(self.db, "repo", {"full_name": "alice/a1", "enabled": True}))
            self.r._start_cycle()
            self.r._recover_hosted(True, "alice", "alice/a1", None)
            self.assertIsNone(self.db.one("SELECT 1 FROM recovery_write_fences"))
            self.assertIsNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"),
                              "the recovery re-read and completed once the fence settled")
            self.db.x("INSERT INTO managed_variables(repo,owner,github_id,value,updated_at,recovery_pending,"
                      "baseline_updated_at) VALUES('alice/a1','alice',44,?,?,1,?)", (fleet_value(), NOW, BASELINE))
            self.g.vars["alice/a1"] = fleet_value()

    def test_fe_forbidden_new_attempt_keeps_earlier_ambiguous_write_for_confirm_hosted(self):
        self._hook_transport()
        self.db.x("UPDATE repos SET github_id=44 WHERE full_name='alice/a1'")
        self.g.repos["alice/a1"] = {"id": 44}
        self.db.x("""INSERT INTO routing_write_intents(repo,owner,github_id,value,started_at,state)
                     VALUES('alice/a1','alice',44,?,1,'ambiguous')""", (fleet_value(),))
        self.hooks.append(lambda method, path: (403, {}, b'{"message":"Forbidden"}') if method == "PATCH" else None)
        self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(self.db.one("SELECT state,value,started_at,prior FROM routing_write_intents"),
                         {"state": "ambiguous", "value": fleet_value(), "started_at": 1, "prior": None})
        self.hooks.clear()
        self.g.vars["alice/a1"] = HOSTED
        self.assertIsNone(self.r.confirm_hosted("alice/a1"))
        self.assertIsNone(self.db.one("SELECT 1 FROM routing_write_intents"))

    def test_fe_new_attempt_ambiguous_too_stays_ambiguous(self):
        self._hook_transport()
        self.db.x("""INSERT INTO routing_write_intents(repo,owner,github_id,value,started_at,state)
                     VALUES('alice/a1','alice',NULL,'"old"',1,'ambiguous')""")
        self.hooks.append(lambda method, path: (502, {}, b"{}") if method == "PATCH" else None)
        self.r.run(apply=True, owner_filter="alice")
        self.assertEqual(self._intent()["state"], "ambiguous")
        self.assertIsNone(self.db.one("SELECT 1 FROM managed_variables WHERE repo='alice/a1'"))

    def test_fg_confirm_hosted_rechecks_inventory_identity_when_committing(self):
        self._recovery(value=HOSTED)
        self.db.raise_alert("hosted-recovery", "alice/a1", "synthetic")

        def discovery_replaces_during_reads(method, path):
            if method == "GET" and path.endswith("/variables/CI_RUNNER"):
                self.db.x("UPDATE repos SET github_id=45 WHERE full_name='alice/a1'")

        self.hooks.append(discovery_replaces_during_reads)
        self.db.x("UPDATE repos SET ci_runner='' WHERE full_name='alice/a1'")
        self.assertIn("refresh inventory", self.r.confirm_hosted("alice/a1"))
        self.assertEqual(self._status()["recovery_pending"], 1)
        self.assertEqual(self.db.one("SELECT ci_runner FROM repos WHERE full_name='alice/a1'")["ci_runner"], "")
        self.assertTrue(self.db.one(
            "SELECT 1 FROM alerts WHERE kind='hosted-recovery' AND key='alice/a1' AND resolved_at IS NULL"))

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

    def test_placement_does_not_require_a_capacity_reading_from_kubernetes_workers(self):
        """Kubernetes workers are never sampled; with placement on they still count as online (slots apply)."""
        self.r.cfg["placement"]["enabled"] = True
        self.db.x("UPDATE machines SET capacity_checked_at=NULL")
        self.assertFalse(self.r.pool_online())
        self.db.x("UPDATE machines SET kind='kubernetes'")
        self.r.in_inventory = lambda machine: True  # the synthetic worker is not in [kubernetes_workers]
        self.assertTrue(self.r.pool_online())
        self.assertTrue(self.r.pool_online("alice/a1"))

    def test_a_worker_held_out_of_live_placement_does_not_count_as_online(self):
        from cipool import live
        self.db.live_guard = None
        self.db.put("apply", "1")
        self.assertTrue(self.r.pool_online("alice/a1"))
        self.db.put(live.CHECKED_WORKERS, "[]")  # deferred at a restart, or enabled after the approval
        self.assertFalse(self.r.pool_online("alice/a1"))
        self.db.put(live.CHECKED_WORKERS, '["m1"]')
        self.assertTrue(self.r.pool_online("alice/a1"))

    def test_worker_reserved_for_other_repo_does_not_make_this_repo_eligible(self):
        self.db.x("UPDATE machines SET allowed='bob/b1' WHERE name='m1'")
        self.assertTrue(self.r.pool_online())
        self.assertFalse(self.r.pool_online("alice/a1"))
        rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(rows[0]["target"], "hosted")
        self.assertIn("no pool machine online", rows[0]["reason"])
        self.assertEqual(self.g.vars["alice/a1"], HOSTED)

    def test_worker_allow_list_routes_each_repo_independently(self):
        add_repo(self.db, "alice/a2")
        self.db.x("UPDATE machines SET allowed='alice/a1' WHERE name='m1'")
        rows = {row["repo"]: row for row in self.r.run(apply=True, owner_filter="alice")}
        self.assertEqual(rows["alice/a1"]["target"], "fleet")
        self.assertEqual(rows["alice/a2"]["target"], "hosted")
        self.assertEqual(self.g.vars["alice/a1"], fleet_value())
        self.assertEqual(self.g.vars["alice/a2"], HOSTED)

    def test_disabled_draining_and_stale_workers_are_not_eligible(self):
        self.db.x("UPDATE machines SET enabled=0 WHERE name='m1'")
        self.assertFalse(self.r.pool_online("alice/a1"))
        self.db.x("UPDATE machines SET enabled=1,probe_checked_at=? WHERE name='m1'", (NOW - 1000,))
        self.assertFalse(self.r.pool_online("alice/a1"))

    def test_stale_usage_estimate_requires_capacity_allowed_for_a_selected_repo(self):
        owner = self.db.one("SELECT * FROM owners WHERE login='alice'")
        scan = CompletedScan(NOW - 1000, ("alice/a1",), (("alice/a1", None),))
        quota = QuotaUsage(1900, 1900, 0)
        repo = self.db.one("SELECT * FROM repos WHERE full_name='alice/a1'")
        self.db.x("UPDATE machines SET allowed='bob/b1' WHERE name='m1'")
        self.assertFalse(self.r._estimate_supports_write(owner, [repo], 200, quota, scan))
        self.db.x("UPDATE machines SET allowed='alice/a1' WHERE name='m1'")
        self.assertTrue(self.r._estimate_supports_write(owner, [repo], 200, quota, scan))

    def test_backoff_and_stale_capacity_workers_are_not_eligible(self):
        self.db.x("UPDATE machines SET allowed='alice/a1' WHERE name='m1'")
        self.assertTrue(self.r.pool_online("alice/a1"))
        self.db.x("UPDATE machines SET backoff_until=? WHERE name='m1'", (NOW + 60,))
        self.assertFalse(self.r.pool_online("alice/a1"))
        self.db.x("UPDATE machines SET backoff_until=0 WHERE name='m1'")
        self.r.cfg["placement"] = {"enabled": True}
        self.db.x("UPDATE machines SET capacity_checked_at=NULL WHERE name='m1'")
        self.assertFalse(self.r.pool_online("alice/a1"))
        self.db.x("UPDATE machines SET capacity_checked_at=? WHERE name='m1'", (NOW,))
        self.assertTrue(self.r.pool_online("alice/a1"))

    def test_missing_required_fleet_label_is_not_eligible(self):
        self.r.cfg["fleet_labels"] = ["self-hosted", "fleet", "approved"]
        self.assertFalse(self.r.pool_online("alice/a1"))

    def test_transient_saturation_keeps_healthy_worker_routable(self):
        self.db.x("INSERT INTO runners(name,machine,repo,state) VALUES('busy','m1','bob/b1','busy')")
        self.assertTrue(self.r.pool_online("alice/a1"))
        rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(rows[0]["target"], "fleet")
        self.assertEqual(self.g.vars["alice/a1"], fleet_value())

    def test_stale_estimate_write_rechecks_repository_specific_capacity(self):
        scan = CompletedScan(NOW - 1000, ("alice/a1",), (("alice/a1", None),))
        observation = RoutingObservation(scan.cutoff, "auto", scan, 1900, 200)
        with mock.patch.object(self.r.ledger, "is_current", return_value=True):
            self.db.x("UPDATE machines SET allowed='bob/b1' WHERE name='m1'")
            self.assertFalse(self.r._write_allowed("alice", "alice/a1", None, "fleet", None,
                                                   observation, deadline=False))
            self.db.x("UPDATE machines SET allowed='alice/a1' WHERE name='m1'")
            self.assertTrue(self.r._write_allowed("alice", "alice/a1", None, "fleet", None,
                                                  observation, deadline=False))

    def test_stale_revalidation_uses_the_repos_own_target(self):
        """Same hysteresis on the stale path: a repository already on the pool stays on it at 250 remaining."""
        self.db.x("""UPDATE owners SET allowance_minutes=500, reserve_minutes=200, hysteresis_minutes=100,
                     last_target='hosted' WHERE login='alice'""")
        self.db.x("UPDATE repos SET ci_runner=? WHERE full_name='alice/a1'", (fleet_value(),))
        self.db.x("UPDATE machines SET allowed='alice/a1' WHERE name='m1'")
        scan = CompletedScan(NOW - 1000, ("alice/a1",), (("alice/a1", None),))
        observation = RoutingObservation(scan.cutoff, "auto", scan, 250, 200)
        with mock.patch.object(self.r.ledger, "is_current", return_value=True):
            self.assertTrue(self.r._write_allowed("alice", "alice/a1", None, "fleet", None,
                                                  observation, deadline=False))

    def test_stale_estimate_is_not_usable_for_a_repo_without_a_worker_when_a_sibling_has_one(self):
        """Allowance 500, usage 250, reserve 200, hysteresis 100. A is hosted with a worker; B is on the pool with none.

        A being online must not make B's fleet decision, and so the stale estimate, usable for B.
        """
        add_repo(self.db, "alice/a2")
        self.db.x("""UPDATE owners SET allowance_minutes=500, reserve_minutes=200, hysteresis_minutes=100,
                     last_target='fleet' WHERE login='alice'""")
        self.db.x("UPDATE repos SET ci_runner=? WHERE full_name='alice/a1'", (HOSTED,))
        self.db.x("UPDATE repos SET ci_runner=? WHERE full_name='alice/a2'", (fleet_value(),))
        self.db.x("UPDATE machines SET allowed='alice/a1' WHERE name='m1'")  # only a1 has a worker
        owner = self.db.one("SELECT * FROM owners WHERE login='alice'")
        repos = [self.db.one("SELECT * FROM repos WHERE full_name=?", (name,)) for name in ("alice/a1", "alice/a2")]
        scan = CompletedScan(NOW - 1000, ("alice/a1", "alice/a2"), (("alice/a1", None), ("alice/a2", None)))
        decisions = {}
        self.r._route_estimate(owner, repos, 200, None, QuotaUsage(250, 250, 0), scan, False, None, decisions, {})
        rows = {row["repo"]: row for row in decisions["alice"]}
        self.assertEqual(rows["alice/a1"]["target"], "hosted")
        self.assertEqual(rows["alice/a2"]["target"], "fleet", "B holds its route rather than reporting hosted")
        self.assertIn("usage unknown: holding existing routing", rows["alice/a2"]["reason"])
        self.assertEqual(writes(self.g), [])

    def test_unknown_usage_holds_existing_target_when_worker_is_ineligible(self):
        self.db.x("UPDATE owners SET last_target='fleet' WHERE login='alice'")
        self.db.x("UPDATE repos SET ci_runner=? WHERE full_name='alice/a1'", (fleet_value(),))
        self.db.x("UPDATE machines SET allowed='bob/b1' WHERE name='m1'")
        with mock.patch.object(self.r, "_billing", return_value=(None, "billing usage unreadable")):
            rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(rows[0]["target"], "fleet")
        self.assertIn("usage unknown: holding existing routing", rows[0]["reason"])
        self.assertEqual(writes(self.g), [])

    def test_unknown_usage_holds_each_repos_route_when_owner_targets_differ(self):
        add_repo(self.db, "alice/a2")
        self.db.x("UPDATE machines SET allowed='alice/a1' WHERE name='m1'")
        self.db.x("UPDATE repos SET ci_runner=? WHERE full_name='alice/a1'", (fleet_value(),))
        self.db.x("UPDATE repos SET ci_runner=? WHERE full_name='alice/a2'", (HOSTED,))
        self.db.x("UPDATE owners SET last_target='hosted' WHERE login='alice'")
        with mock.patch.object(self.r, "_billing", return_value=(None, "billing usage unreadable")):
            rows = {row["repo"]: row for row in self.r.run(apply=True, owner_filter="alice")}
        self.assertEqual(rows["alice/a1"]["target"], "fleet")
        self.assertEqual(rows["alice/a2"]["target"], "hosted")
        self.assertEqual(writes(self.g), [])

    def test_hysteresis_uses_each_repos_own_target_when_siblings_differ(self):
        """Remaining 250, reserve 200, hysteresis 100: a repository already on the pool stays there up to 300.

        The owner row records only the last repository written. An ineligible sibling that goes hosted must not
        lower the threshold for the eligible repository, which is still on the pool.
        """
        add_repo(self.db, "alice/a2")
        self.db.x("""UPDATE owners SET allowance_minutes=500, reserve_minutes=200, hysteresis_minutes=100,
                     last_target='fleet' WHERE login='alice'""")
        self.g.usage["alice"] = {"usageItems": [item(quantity=250, repositoryName="a1")]}
        self.db.x("UPDATE machines SET allowed='alice/a1' WHERE name='m1'")  # only a1 has a worker
        self.db.x("UPDATE repos SET ci_runner=? WHERE full_name IN ('alice/a1','alice/a2')", (fleet_value(),))
        self.g.vars.update({"alice/a1": fleet_value(), "alice/a2": fleet_value()})

        first = {row["repo"]: row for row in self.r.run(apply=True, owner_filter="alice")}
        self.assertEqual((first["alice/a1"]["target"], first["alice/a2"]["target"]), ("fleet", "hosted"))
        self.assertEqual(self.g.vars["alice/a2"], HOSTED)
        self.assertEqual(self.db.one("SELECT last_target FROM owners WHERE login='alice'")["last_target"], "hosted",
                         "the sibling's write is what the owner row now records")

        self.g.calls.clear()
        second = {row["repo"]: row for row in self.r.run(apply=True, owner_filter="alice")}
        self.assertEqual(second["alice/a1"]["target"], "fleet")
        self.assertEqual(self.g.vars["alice/a1"], fleet_value(), "unchanged usage keeps the eligible repo on the pool")
        self.assertEqual([c for c in writes(self.g) if "/alice/a1/" in c[1]], [])

    def test_exhausted_allowance_keeps_future_pool_target_and_does_not_change_queued_jobs(self):
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        self.db.x("UPDATE machines SET allowed='bob/b1' WHERE name='m1'")
        queue_job(self.g, "alice/a1", 9876)
        rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(rows[0]["target"], "fleet")
        self.assertIn("allowance exhausted", rows[0]["reason"])
        self.assertEqual(self.g.jobs_[9876][0]["status"], "queued")
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='fleet-offline' AND key='alice'"))

    def test_worker_removed_from_allow_list_during_read_blocks_pool_write(self):
        """Exact usage with allowance left picks the pool; the worker stops allowing the repo before the write."""
        orig = self.r.gh.get_variable

        def racing(login, repo):
            value = orig(login, repo)
            self.db.x("UPDATE machines SET allowed='bob/b1' WHERE name='m1'")
            return value
        with mock.patch.object(self.r.gh, "get_variable", side_effect=racing):
            rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(writes(self.g), [])
        self.assertIn("routing inputs changed before write", rows[0]["reason"])
        self.assertEqual(rows[0]["applied"], 0)

    def test_worker_removed_during_read_still_writes_pool_when_allowance_exhausted(self):
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        orig = self.r.gh.get_variable

        def racing(login, repo):
            value = orig(login, repo)
            self.db.x("UPDATE machines SET allowed='bob/b1' WHERE name='m1'")
            return value
        with mock.patch.object(self.r.gh, "get_variable", side_effect=racing):
            rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(rows[0]["applied"], 1)
        self.assertEqual(self.g.vars["alice/a1"], fleet_value(), "queued beats blocked once the allowance is spent")

    def test_exhausted_allowance_without_an_enabled_worker_stays_hosted_by_default(self):
        """if-enabled: no enabled worker can serve a1, so a spent allowance keeps it hosted."""
        self.db.put("pool_without_worker", "if-enabled")
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        self.db.x("UPDATE machines SET allowed='bob/b1' WHERE name='m1'")
        rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(rows[0]["target"], "hosted")
        self.assertIn("no enabled worker can serve this repository", rows[0]["reason"])
        self.assertNotEqual(self.g.vars.get("alice/a1"), fleet_value())
        self.assertTrue(self.db.one("SELECT 1 FROM alerts WHERE kind='fleet-offline' AND key='alice'"),
                        "the operator still hears that nothing can serve the spent account")

    def test_exhausted_allowance_with_an_enabled_but_offline_worker_queues_on_the_pool(self):
        self.db.put("pool_without_worker", "if-enabled")
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        self.db.x("UPDATE machines SET online=0 WHERE name='m1'")
        rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(rows[0]["target"], "fleet")
        self.assertIn("an enabled worker can serve it", rows[0]["reason"])
        self.assertEqual(self.g.vars["alice/a1"], fleet_value())

    def test_never_mode_keeps_an_exhausted_repository_hosted_while_its_worker_is_offline(self):
        self.db.put("pool_without_worker", "never")
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        self.db.x("UPDATE machines SET online=0 WHERE name='m1'")
        rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(rows[0]["target"], "hosted")
        self.assertIn("pool_without_worker=never", rows[0]["reason"])

    def test_disk_scratch_routing_and_dispatch_agree_on_podman(self):
        self.db.put("pool_without_worker", "if-enabled")
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        self.db.x("UPDATE machines SET container_runtime='podman' WHERE name='m1'")
        self.assertTrue(self.r.pool_online("alice/a1"))
        self.e.cfg["runner"].update(read_only_root=True, scratch_medium="disk")
        self.assertFalse(self.r.pool_online("alice/a1"))
        self.assertFalse(self.r.pool_enabled("alice/a1"))
        self.assertFalse(self.e._free_machines())
        self.assertEqual(self.r.run(apply=True, repo_filter="alice/a1")[0]["target"], "hosted")
        self.assertNotEqual(self.g.vars.get("alice/a1"), fleet_value())

        add_machine(self.db, "m2")
        self.db.x("UPDATE machines SET container_runtime='docker', allowed='alice/a1' WHERE name='m2'")
        self.assertTrue(self.r.pool_online("alice/a1"))
        self.assertTrue(self.r.pool_enabled("alice/a1"))
        self.assertFalse(self.r.pool_enabled("bob/b1"))
        self.assertEqual([m["name"] for m in self.e._free_machines()], ["m2"])
        self.assertEqual(self.r.run(apply=True, repo_filter="alice/a1")[0]["target"], "fleet")

    def test_disabled_worker_does_not_count_as_enabled(self):
        self.db.put("pool_without_worker", "if-enabled")
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        self.db.x("UPDATE machines SET enabled=0 WHERE name='m1'")
        self.assertEqual(self.r.run(apply=True, repo_filter="alice/a1")[0]["target"], "hosted")
        self.db.x("UPDATE machines SET enabled=1, slots=0 WHERE name='m1'")
        self.assertEqual(self.r.run(apply=True, repo_filter="alice/a1")[0]["target"], "hosted", "zero slots")

    def test_enabled_worker_removed_from_inventory_does_not_count_under_if_enabled(self):
        """A static-ssh row left enabled after its ssh_hosts entry is removed cannot run jobs, so it keeps a1 hosted."""
        self.db.put("pool_without_worker", "if-enabled")
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        self.db.x("UPDATE machines SET kind='static-ssh' WHERE name='m1'")
        self.e.ssh_hosts = {}
        rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(rows[0]["target"], "hosted")
        self.db.x("UPDATE machines SET online=0 WHERE name='m1'")
        self.assertEqual(self.r.run(apply=True, repo_filter="alice/a1")[0]["target"], "hosted")
        self.e.ssh_hosts = {"m1": "m1.test"}
        self.assertEqual(self.r.run(apply=True, repo_filter="alice/a1")[0]["target"], "fleet")

    def test_policy_change_during_read_blocks_the_pending_hosted_write(self):
        self.db.put("pool_without_worker", "never")
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        self.db.x("UPDATE machines SET online=0 WHERE name='m1'")
        self.g.vars["alice/a1"] = fleet_value()
        read_variable = self.r.gh.get_variable

        def racing(login, repo):
            value = read_variable(login, repo)
            self.db.put("pool_without_worker", "always")
            return value

        with mock.patch.object(self.r.gh, "get_variable", side_effect=racing):
            rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(writes(self.g), [])
        self.assertIn("routing inputs changed before write", rows[0]["reason"])
        self.assertEqual(self.r.run(apply=True, repo_filter="alice/a1")[0]["target"], "fleet")

    def test_worker_disabled_during_read_blocks_an_exhausted_pool_write_under_if_enabled(self):
        self.db.put("pool_without_worker", "if-enabled")
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        self.db.x("UPDATE machines SET online=0 WHERE name='m1'")
        orig = self.r.gh.get_variable

        def racing(login, repo):
            value = orig(login, repo)
            self.db.x("UPDATE machines SET enabled=0 WHERE name='m1'")
            return value
        with mock.patch.object(self.r.gh, "get_variable", side_effect=racing):
            rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual(writes(self.g), [])
        self.assertIn("routing inputs changed before write", rows[0]["reason"])

    def test_filtered_run_does_not_clear_owner_alert_while_a_sibling_has_no_worker(self):
        add_repo(self.db, "alice/a2")
        self.g.usage["alice"] = {"usageItems": [item(quantity=2000, repositoryName="a1")]}
        self.db.x("UPDATE machines SET allowed='alice/a1' WHERE name='m1'")  # only a1 has a worker
        full = {row["repo"]: row for row in self.r.run(apply=True, owner_filter="alice")}
        self.assertEqual(full["alice/a2"]["target"], "fleet")
        open_alert = "SELECT 1 FROM alerts WHERE kind='fleet-offline' AND key='alice' AND resolved_at IS NULL"
        self.assertTrue(self.db.one(open_alert))

        rows = self.r.run(apply=True, repo_filter="alice/a1")
        self.assertEqual([r["repo"] for r in rows], ["alice/a1"])
        self.assertEqual(rows[0]["target"], "fleet")
        self.assertTrue(self.db.one(open_alert), "a filtered run must not clear an alert for a2's missing worker")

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
            self._elapse(clock, 0.5 * self.r.cfg["router_interval_s"] + 1)  # this read used up the write window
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

    def _elapse(self, clock, seconds):
        """Time passes during a cycle; the engine's probe loop runs in its own thread and keeps workers fresh."""
        clock[0] += seconds
        self.db.x("UPDATE machines SET probe_checked_at=?", (clock[0],))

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
            self._elapse(clock, 0.5 * self.r.cfg["router_interval_s"] / 10.5)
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
            self._elapse(clock, 0.5 * self.r.cfg["router_interval_s"] / 2.5)  # the third read ends past the deadline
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
                self._elapse(clock, 0.5 * self.r.cfg["router_interval_s"] + 1)  # this PATCH uses up the write window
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
