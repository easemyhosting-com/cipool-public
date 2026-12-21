"""Run the composite action policy with synthetic GitHub contexts and tool versions."""

import os
from pathlib import Path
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
        # Today is DAY; date arithmetic (-d) runs the real GNU date on the given expression.
        clock = self.root / "date"
        clock.write_text(
            '#!/bin/sh\ncase " $* " in *" -d "*) exec /usr/bin/date "$@" ;; esac\n'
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
            ["bash", POLICY],
            cwd=self.root,
            env={**context, **overrides},
            check=True,
            capture_output=True,
        )
        return dict(
            line.split("=", 1)
            for line in (out.read_text() + env.read_text()).splitlines()
        )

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
            first["key"].startswith("cipool-v1-42-Linux-ARM64-npm-2026-12-20-")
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
        self.assertTrue(today["key"].startswith("cipool-v1-42-Linux-ARM64-npm-2026-12-20-"))
        self.assertEqual(today["restore"], today["key"].replace("-2026-12-20-", "-2026-12-19-"))
        # Tomorrow's job may restore today's snapshot, and the day after may not.
        self.assertEqual(self.policy(DAY="2026-12-21")["restore"], today["key"])
        later = self.policy(DAY="2026-12-22")
        self.assertNotIn(today["key"], (later["key"], later["restore"]))
        for day, previous in (("2027-01-01", "2026-12-31"), ("2028-03-01", "2028-02-29")):
            result = self.policy(DAY=day)
            self.assertEqual(result["restore"], result["key"].replace(f"-{day}-", f"-{previous}-"))
        # The restore key is a full key: same length as the primary key, so it cannot prefix-match others.
        self.assertEqual(len(today["restore"]), len(today["key"]))
        self.assertEqual(self.policy(DAY="not-a-date"), {})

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
