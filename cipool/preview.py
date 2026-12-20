"""One dashboard routing preview at a time. Results last until the next preview or restart."""

import threading

from .usage import month_key


class RoutingPreview:
    def __init__(self, engine):
        self.engine = engine
        self.lock = threading.Lock()
        self.thread = None
        self.sync_running = False
        self.result = {"status": "idle"}
        self.scope = None

    def _busy(self):
        return self.sync_running or (self.thread is not None and self.thread.is_alive())

    def _scope(self):
        # Capture eligible ledger repositories and policy inputs in one SQLite read. Billing
        # observations and the ledger checkpoint itself can change as part of the preview.
        rows = self.engine.db.q("""
            SELECT o.login, o.enabled, o.usage_mode, o.allowance_minutes, o.reserve_minutes,
                   o.hysteresis_minutes, o.account_type, r.full_name, r.github_id, r.accessible,
                   r.private, r.archived, r.enabled AS repo_enabled, r.workflow_verified, r.concurrent_jobs,
                   r.expected_job_minutes, r.ci_runner
            FROM owners o LEFT JOIN repos r ON r.owner=o.login
            ORDER BY o.login, r.full_name
        """)
        return month_key(self.engine.now()), rows

    def status(self):
        with self.lock:
            if self.result["status"] == "complete" and self.scope != self._scope():
                self.result = {"status": "stale"}
            return self.result

    def run_sync(self):
        with self.lock:
            if self._busy() or self.engine.draining.is_set():
                return None
            self.sync_running = True
        try:
            return self.engine.router.run(apply=False, rotate=False)
        finally:
            with self.lock:
                self.sync_running = False

    def start(self):
        with self.lock:
            if self._busy() or self.engine.draining.is_set():
                return False
            self.result = {"status": "queued"}
            self.scope = None
            self.thread = threading.Thread(
                target=self._run, name="router-preview", daemon=True
            )
            try:
                self.thread.start()
            except RuntimeError:
                self.result = {"status": "failed"}
                raise
            return True

    def _begin(self):
        with self.lock:
            if self.engine.draining.is_set():
                return False
            self.scope = self._scope()
            self.result = {"status": "running"}
            return True

    def _run(self):
        try:
            rows = self.engine.router.run(apply=False, begin_preview=self._begin)
            with self.lock:
                if self.engine.draining.is_set():
                    self.result = {"status": "stopped"}
                elif self.scope != self._scope():
                    self.result = {"status": "stale"}
                else:
                    self.result = {"status": "complete", "rows": rows}
        except Exception:  # noqa: BLE001 - Report thread failures without exposing error details.
            with self.lock:
                self.result = {"status": "failed"}

    def worker(self):
        with self.lock:
            return self.thread
