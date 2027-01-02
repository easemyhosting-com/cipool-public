"""Run the composite action policy with synthetic GitHub contexts and tool versions."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

POLICY = Path(__file__).resolve().parents[1] / "actions/cache/policy.sh"


class CachePolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for tool in ("npm", "pnpm", "node", "python", "go"):
            binary = self.root / tool
            binary.write_text('#!/bin/sh\necho "${VERSION:-1}"\n')
            binary.chmod(0o755)
        # Keep the synthetic toolchain isolated, but use the caller's modern Bash
        # and GNU coreutils when macOS provides older BSD tools in os.defpath.
        self.bash = shutil.which("bash") or "bash"
        if gsha256sum := shutil.which("gsha256sum"):
            (self.root / "sha256sum").symlink_to(gsha256sum)
        # Ubuntu's uutils rejects renamed commands. Run date under its original
        # name for arithmetic, bypassing the fixture clock at the front of PATH.
        self.real_date = shutil.which("gdate") or shutil.which("date", path=os.defpath)
        self.assertIsNotNone(self.real_date, "Install coreutils for the cache policy tests")
        clock = self.root / "date"
        clock.write_text(
            '#!/bin/sh\ncase " $* " in *" -d "*) exec "$REAL_DATE" "$@" ;; esac\n'
            'echo "${DAY:-2026-12-20}"\n'
        )
        clock.chmod(0o755)
        self.touch("package.json", "package-lock.json")

    def touch(self, *files):
        for name in files:
            (self.root / name).touch()

    def policy(self, **overrides):
        out, env = self.root / "out", self.root / "env"
        out.write_text("")
        env.write_text("")
        context = dict(
            PATH=f"{self.root}:{os.defpath}",
            REAL_DATE=self.real_date,
            PROFILE="auto",
            RUNNER_TEMP=str(self.root),
            GITHUB_ENV=str(env),
            GITHUB_OUTPUT=str(out),
            RUNNER_KIND="self-hosted",
            RUNNER_OS="Linux",
            RUNNER_ARCH="ARM64",
            GITHUB_REPOSITORY_ID="42",
            GITHUB_EVENT_NAME="push",
            GITHUB_REF="refs/heads/topic",
            PRIVATE_REPO="true",
            DEFAULT_BRANCH="main",
            GITHUB_ACTOR="developer",
            GITHUB_TRIGGERING_ACTOR="developer",
        )
        subprocess.run(
            [self.bash, POLICY],
            cwd=self.root,
            env={**context, **overrides},
            check=True,
            capture_output=True,
        )
        values, lines = {}, iter((out.read_text() + env.read_text()).splitlines())
        for line in lines:
            if "<<" in line:
                name, end = line.split("<<", 1)
                values[name] = list(iter(lambda: next(lines), end))
            else:
                name, values[name] = line.split("=", 1)
        return values

    def test_scope(self):
        for event in (
            "pull_request",
            "pull_request_target",
            "schedule",
            "workflow_dispatch",
        ):
            self.assertEqual(self.policy(GITHUB_EVENT_NAME=event), {})
        for name, value in dict(
            PRIVATE_REPO="false",
            RUNNER_KIND="github-hosted",
            RUNNER_OS="Windows",
            GITHUB_ACTOR="ci[bot]",
            GITHUB_TRIGGERING_ACTOR="ci[bot]",
        ).items():
            self.assertEqual(self.policy(**{name: value}), {})
        for ref in ("refs/tags/v1", "refs/heads/dependabot/example"):
            self.assertEqual(self.policy(GITHUB_REF=ref), {})
        self.assertEqual(
            self.policy(
                GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main"
            ),
            self.policy(),
        )

    def test_compatibility(self):
        first = self.policy()
        self.assertTrue(
            first["key"].startswith("cipool-v2-42-Linux-ARM64-npm-2026-12-20-")
        )
        self.assertEqual(first["path"], first["npm_config_cache"] + "/_cacache")
        for name, value in dict(
            DAY="2026-12-21", VERSION="2", RUNNER_ARCH="X64", GITHUB_REPOSITORY_ID="43"
        ).items():
            self.assertNotEqual(self.policy(**{name: value})["key"], first["key"])
        (self.root / "package-lock.json").write_text("updated")
        self.assertNotEqual(self.policy()["key"], first["key"])

    def test_reuse_window(self):
        today = self.policy()
        self.assertTrue(today["key"].startswith("cipool-v2-42-Linux-ARM64-npm-2026-12-20-"))
        self.assertEqual(today["restore"][0], today["key"].replace("-2026-12-20-", "-2026-12-19-"))
        # Tomorrow's job may restore today's snapshot, and the day after may not.
        self.assertEqual(self.policy(DAY="2026-12-21")["restore"][0], today["key"])
        later = self.policy(DAY="2026-12-22")
        for prefix in (later["key"], *later["restore"]):
            self.assertFalse(today["key"].startswith(prefix), prefix)
        for day, previous in (("2027-01-01", "2026-12-31"), ("2028-03-01", "2028-02-29")):
            result = self.policy(DAY=day)
            self.assertEqual(result["restore"][0], result["key"].replace(f"-{day}-", f"-{previous}-"))
        self.assertEqual(self.policy(DAY="not-a-date"), {})

    def test_a_changed_lockfile_reuses_downloads_from_the_same_toolchain_only(self):
        def restores(saved, job):
            return any(saved["key"].startswith(prefix) for prefix in (job["key"], *job["restore"]))

        saved = self.policy()
        (self.root / "package-lock.json").write_text("updated")
        self.assertTrue(restores(saved, self.policy()))
        self.assertTrue(restores(saved, self.policy(DAY="2026-12-21")))
        self.assertFalse(restores(saved, self.policy(DAY="2026-12-22")))
        for name, value in dict(VERSION="2", RUNNER_ARCH="X64", GITHUB_REPOSITORY_ID="4").items():
            self.assertFalse(restores(saved, self.policy(**{name: value})), name)
        self.touch("pnpm-lock.yaml")
        self.assertFalse(restores(saved, self.policy(PROFILE="pnpm")))

    def test_built_wheels_and_compiler_data_need_an_exact_match(self):
        for profile, lock in (("next", "package-lock.json"), ("pip", "requirements.txt")):
            with self.subTest(profile=profile):
                self.touch(lock)
                saved = self.policy(PROFILE=profile)
                self.assertEqual(saved["restore"], [saved["key"].replace("-2026-12-20-", "-2026-12-19-")])
                (self.root / lock).write_text("updated")
                changed = self.policy(PROFILE=profile)
                self.assertFalse(any(saved["key"].startswith(k) for k in (changed["key"], *changed["restore"])))

    def test_a_restored_snapshot_is_never_saved_again(self):
        action = (POLICY.parent / "action.yml").read_text()
        self.assertIn("steps.cache.outputs.cache-matched-key == ''", action.split("Save a new entry")[1])

    def test_build(self):
        first = self.policy(PROFILE="next")
        self.assertEqual(first["path"], ".next/cache/turbopack")
        self.assertNotEqual(first["key"], self.policy()["key"])
        self.touch("page.tsx")
        self.assertEqual(first, self.policy(PROFILE="next"))
        self.touch("next.config.ts")
        self.assertNotEqual(first["key"], self.policy(PROFILE="next")["key"])

    def test_profiles(self):
        lock = self.root / "package-lock.json"
        lock.unlink()
        self.assertEqual(self.policy(), {})
        self.assertEqual(self.policy(PROFILE="next"), {})
        lock.symlink_to("package.json")
        self.assertEqual(self.policy(PROFILE="npm"), {})
        self.touch("pnpm-lock.yaml", "requirements.txt", "go.sum", "go.mod")
        self.assertEqual(self.policy(), {})
        self.assertEqual(self.policy(PROFILE="unknown"), {})
        for tool, setting in (
            ("pip", "PIP_CACHE_DIR"),
            ("go", "GOMODCACHE"),
            ("pnpm", "PNPM_CONFIG_STORE_DIR"),
        ):
            result = self.policy(PROFILE=tool)
            self.assertEqual(result["path"], str(self.root / "cipool-cache" / tool))
            self.assertEqual(result[setting], result["path"])
