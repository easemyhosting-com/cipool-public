import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import check_hygiene  # noqa: E402


class HygieneTests(unittest.TestCase):
    def test_repo_itself_is_clean(self):
        findings = check_hygiene.scan_repo(REPO_ROOT, [], include_untracked=False)
        self.assertEqual(findings, [])

    def test_catches_secrets_and_redacts_output(self):
        gh_tok = "_".join(["ghp", "".join(["a1B2", "c3D4"] * 5)])
        pem_hdr = " ".join(["-----BEGIN", "OPENSSH", "PRIVATE", "KEY-----"])
        aws_key = "".join(["AKIA", "12345678", "90ABCDEF"])
        content = f"token = '{gh_tok}'\n{pem_hdr}\naws = '{aws_key}'\n".encode("utf-8")
        findings = check_hygiene.scan_text("sample.txt", content, [])
        rules = {f.rule for f in findings}
        self.assertIn("secret.github-token", rules)
        self.assertIn("secret.private-key", rules)
        self.assertIn("secret.aws-key", rules)
        # Ensure Finding descriptions never leak the matched secret value.
        joined = "\n".join(f"{f.location} {f.rule} {f.message}" for f in findings)
        self.assertNotIn(gh_tok, joined)
        self.assertNotIn(aws_key, joined)

    def test_catches_pii_and_private_network_details(self):
        tail_ip = ".".join(["100", "100", "42", "7"])
        lan_ip = ".".join(["192", "168", "1", "50"])
        tail_host = ".".join(["myhost", "tail1234", "ts", "net"])
        home_path = "/".join(["", "Users", "jdoe", "secret"])
        email = "@".join(["person", "company.org"])
        lines = "\n".join([tail_ip, lan_ip, tail_host, home_path, email]).encode("utf-8")
        findings = check_hygiene.scan_text("docs/note.md", lines, [])
        rules = {f.rule for f in findings}
        self.assertEqual(
            rules,
            {"pii.tailnet-ip", "pii.private-ip", "pii.tailnet-host", "pii.home-path", "pii.email"},
        )

    def test_allows_safe_documentation_placeholders(self):
        safe = "\n".join([
            "ip = 192.0.2.10",
            "loopback = 127.0.0.1",
            "host = worker-a.example.test",
            "tail = example.ts.net",
            "user = ci@example.com",
            "home = /home/cipool/.ssh",
            "token = ghs_one",
        ]).encode("utf-8")
        findings = check_hygiene.scan_text("docs/guide.md", safe, [])
        self.assertEqual(findings, [])

    def test_forbidden_paths(self):
        self.assertIsNotNone(check_hygiene.is_forbidden_path(".env.production"))
        self.assertIsNotNone(check_hygiene.is_forbidden_path("deploy/config.toml"))
        self.assertIsNotNone(check_hygiene.is_forbidden_path("id_ed25519"))
        self.assertIsNotNone(check_hygiene.is_forbidden_path("state/cipool.db"))
        self.assertIsNotNone(check_hygiene.is_forbidden_path("tokens/alice"))
        self.assertIsNone(check_hygiene.is_forbidden_path("deploy/config.example.toml"))
        self.assertIsNone(check_hygiene.is_forbidden_path("deploy/kubernetes/config.example.toml"))

    def test_private_path_and_database_magic_are_checked(self):
        private = "private" + "node99"
        custom = [("local-pattern:test:1", re.compile(private))]
        findings = check_hygiene.scan_text(private + ".bin", b"SQLite format 3\x00", custom)
        self.assertEqual({item.rule for item in findings}, {"local-pattern:test:1", "secret.sqlite"})
        self.assertTrue(all(private not in item.location for item in findings))

    def test_late_nul_does_not_disable_pii_rules_for_readable_text(self):
        at = "@"  # assembled so the repository scan does not see literal addresses
        data = b"a" * 9000 + b"\n" + f"person{at}synthetic.invalid".encode() + b"\n\x00tail"
        self.assertIn("pii.email", {f.rule for f in check_hygiene.scan_text("notes.txt", data, [])})
        short = b"\x00" + f"a{at}b.co".encode() + b"\x00"
        self.assertIn("pii.email", {f.rule for f in check_hygiene.scan_text("asset.bin", short, [])})
        utf16 = ("x" * 50_000 + f" person{at}synthetic.invalid").encode("utf-16-le")
        with mock.patch.object(check_hygiene, "scan_line", wraps=check_hygiene.scan_line) as scanned:
            self.assertNotIn("pii.email", {f.rule for f in check_hygiene.scan_text("wide.txt", utf16, [])})
        segment_scans = [c for c in scanned.call_args_list if c.args[0] != "Git path"]  # skip the filename check
        self.assertEqual(segment_scans, [], "one-character UTF-16 segments get no full PII scan")
        anchored = [("local-pattern:test:1", re.compile("^bob$"))]
        self.assertEqual([f.rule for f in check_hygiene.scan_text("asset.bin", b"\x00bob\x00", anchored)],
                         ["local-pattern:test:1"])
        binary = bytes(range(256)) * 4 + b"\x00\x89PNG\x01\x02"
        self.assertEqual(check_hygiene.scan_text("image.png", binary, []), [])

    def test_github_role_addresses_are_not_personal_data(self):
        at = "@"  # assembled so the repository scan does not see literal addresses
        merge = f"dev <12345+dev{at}users.noreply.github.com>\nGitHub <noreply{at}github.com>\nMerge pull request"
        dependabot = (
            f"dependabot[bot] <49699333+dependabot[bot]{at}users.noreply.github.com>\n"
            f"GitHub <noreply{at}github.com>\n"
            f"Bump demo from 1.0.0 to 1.0.1\n\n"
            f"Signed-off-by: dependabot[bot] <support{at}github.com>"
        )
        self.assertEqual(check_hygiene.scan_metadata("c:commit", merge, []), [])
        self.assertEqual(check_hygiene.scan_metadata("c:commit", dependabot, []), [])
        for address in (
            f"someone{at}github.com",
            f"noreply{at}github.com.attacker.example.org",
            f"support{at}github.com.attacker.example.org",
        ):
            self.assertEqual([f.rule for f in check_hygiene.scan_metadata("c:commit", address, [])], ["pii.email"])

    def test_metadata_does_not_honor_inline_allow_marker(self):
        private = "private" + "node99"
        custom = [("local-pattern:test:1", re.compile(private))]
        findings = check_hygiene.scan_metadata("Commit message", private + " hygiene: allow", custom)
        self.assertEqual([item.rule for item in findings], ["local-pattern:test:1"])

    def test_binary_secrets_are_checked_in_repo_index_and_deleted_history(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def git(*args):
                return check_hygiene.run_git(root, *args).stdout.decode().strip()

            git("init", "-q")
            git("config", "user.name", "CI")
            git("config", "user.email", "ci@example.com")
            git("commit", "--allow-empty", "-qm", "Baseline")
            base = git("rev-parse", "HEAD")

            token = "_".join(["ghp", "a1B2" * 10])
            private = "private" + "node99"
            custom = [("local-pattern:test:1", re.compile(private))]
            filename = "0:café.dat"  # Git also accepts a stage selector at the start of an index path.
            asset = root / filename
            (root / "café.dat").write_bytes(b"clean alias")
            asset.write_bytes(b"binary\x00" + token.encode() + b"\x00" + private.encode())
            git("add", filename, "café.dat")
            asset.write_bytes(b"clean binary\x00")  # The index still holds the original bytes.

            self.assertEqual(check_hygiene.scan_repo(root, custom), [])
            staged = check_hygiene.scan_staged(root, custom)
            self.assertEqual({f.rule for f in staged}, {"secret.github-token", "local-pattern:test:1"})
            self.assertTrue(all(f.location == filename for f in staged))
            git("commit", "-qm", "Add binary asset")
            git("rm", "-qf", filename)
            git("commit", "-qm", "Remove binary asset")
            tip = git("rev-parse", "HEAD")

            findings, _ = check_hygiene.scan_push(root, [("HEAD", tip, "refs/heads/main", base)], custom)
            self.assertEqual({f.rule for f in findings}, {"secret.github-token", "local-pattern:test:1"})
            self.assertTrue(all(f.location.endswith(":" + filename) for f in findings))

    def test_diagnostic_location_redacts_custom_matches(self):
        custom_word = "private" + "node99"
        custom = [("local-pattern:test:1", re.compile(custom_word, re.IGNORECASE))]
        findings = check_hygiene.scan_text(f"notes-{custom_word}.txt", custom_word.encode(), custom)
        self.assertEqual(len(findings), 2)
        self.assertTrue(all(custom_word not in item.location for item in findings))

    def test_custom_patterns_and_push_history_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "CI"], cwd=root, check=True)

            patterns_file = root / ".hygiene-local-patterns"
            custom_word = "private" + "node99"
            patterns_file.write_text(f"# comment\n{custom_word}\n", encoding="utf-8")
            (root / ".gitignore").write_text(".hygiene-local-patterns\n", encoding="utf-8")
            (root / "notes.txt").write_text("clean start\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore", "notes.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

            # Commit 1 introduces a custom PII term; commit 2 removes it.
            (root / "notes.txt").write_text(f"host is {custom_word}\n", encoding="utf-8")
            subprocess.run(["git", "add", "notes.txt"], cwd=root, check=True)
            leaked_message = "leak " + custom_word
            subprocess.run(["git", "commit", "-q", "-m", leaked_message], cwd=root, check=True)
            (root / "notes.txt").write_text("clean again\n", encoding="utf-8")
            subprocess.run(["git", "add", "notes.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "revert leak"], cwd=root, check=True)
            head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

            # Pre-push scan over base..head must still catch the leaked commit!
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "check_hygiene.py"),
                 "--mode", "push", "--repo-root", str(root), "--no-gitleaks"],
                input=f"refs/heads/main {head_sha} refs/heads/main {base_sha}\n",
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("local-pattern:.hygiene-local-patterns", proc.stderr)
            self.assertIn(":commit ", proc.stderr)
            self.assertNotIn(custom_word, proc.stderr)

            # A new destination has no known shared history. An unrelated
            # remote-tracking ref must not hide a removed secret from export.
            subprocess.run(["git", "update-ref", "refs/remotes/private/main", head_sha], cwd=root, check=True)
            proc_new_destination = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "check_hygiene.py"),
                 "--mode", "push", "--repo-root", str(root), "--no-gitleaks"],
                input=f"refs/heads/export {head_sha} refs/heads/export {'0' * 40}\n",
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_new_destination.returncode, 1)
            self.assertIn("local-pattern:.hygiene-local-patterns", proc_new_destination.stderr)
            self.assertNotIn(custom_word, proc_new_destination.stderr)


            # Staged scan on clean index succeeds.
            proc_staged = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "check_hygiene.py"),
                 "--mode", "staged", "--repo-root", str(root), "--no-gitleaks"],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_staged.returncode, 0)

    def test_staged_diff_ignores_noprefix_config_and_scans_quoted_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "CI"], cwd=root, check=True)
            subprocess.run(["git", "config", "diff.noprefix", "true"], cwd=root, check=True)
            custom_word = "private" + "node99"
            (root / ".hygiene-local-patterns").write_text(f"{custom_word}\n", encoding="utf-8")
            (root / "café.txt").write_text(custom_word + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "café.txt"], cwd=root, check=True)
            custom = check_hygiene.load_custom_patterns(root, [])
            findings = check_hygiene.scan_staged(root, custom)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].rule, "local-pattern:.hygiene-local-patterns:1")
            self.assertEqual(findings[0].location, "café.txt:1")

    def test_push_scan_includes_merge_resolution_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "CI"], cwd=root, check=True)
            custom_word = "private" + "node99"
            (root / ".hygiene-local-patterns").write_text(f"{custom_word}\n", encoding="utf-8")
            (root / ".gitignore").write_text(".hygiene-local-patterns\n", encoding="utf-8")
            (root / "notes.txt").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitignore", "notes.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=root, check=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

            subprocess.run(["git", "checkout", "-q", "-b", "other"], cwd=root, check=True)
            (root / "notes.txt").write_text("other side\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "other side"], cwd=root, check=True)
            subprocess.run(["git", "checkout", "-q", "-b", "target", base_sha], cwd=root, check=True)
            (root / "notes.txt").write_text("main side\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "main side"], cwd=root, check=True)
            subprocess.run(["git", "merge", "--no-commit", "other"], cwd=root, check=False)
            (root / "notes.txt").write_text(custom_word + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "notes.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "resolve merge"], cwd=root, check=True)
            (root / "notes.txt").write_text("clean again\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-qam", "remove resolution value"], cwd=root, check=True)
            head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            custom = check_hygiene.load_custom_patterns(root, [])
            findings, _ranges = check_hygiene.scan_push(
                root, [("refs/heads/target", head_sha, "refs/heads/target", base_sha)], custom
            )
            self.assertTrue(any(f.rule.startswith("local-pattern:") for f in findings))
            self.assertNotIn(custom_word, "\n".join(f.location + f.message for f in findings))


class PrePushHookTests(unittest.TestCase):
    def _repo(self, root: Path):
        def git(*args):
            return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                                  text=True).stdout.strip()

        git("init", "-q")
        git("config", "user.email", "ci@example.com")
        git("config", "user.name", "CI")
        (root / "notes.txt").write_text("base\n", encoding="utf-8")
        git("add", "notes.txt")
        git("commit", "-q", "-m", "base")
        base = git("rev-parse", "HEAD")
        (root / "notes.txt").write_text("base\nfeature\n", encoding="utf-8")
        git("commit", "-q", "-a", "-m", "feature")
        head = git("rev-parse", "HEAD")
        (root / ".githooks").mkdir()
        shutil.copy2(REPO_ROOT / ".githooks" / "pre-push", root / ".githooks" / "pre-push")
        (root / "scripts").mkdir()
        (root / "scripts" / "check_hygiene.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "Path('hook-stdin.txt').write_text(sys.stdin.read())\n",
            encoding="utf-8",
        )
        return git, base, head

    def _run_hook(self, root: Path, head: str, remote: str = "origin"):
        return subprocess.run(
            ["sh", str(root / ".githooks" / "pre-push"), remote, "git@example.com:repo.git"],
            cwd=root,
            input=f"refs/heads/feature {head} refs/heads/feature {'0' * 40}\n",
            text=True,
            capture_output=True,
            check=False,
        )

    def test_new_origin_branch_uses_origin_main_as_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git, base, head = self._repo(root)
            git("update-ref", "refs/remotes/origin/main", base)
            proc = self._run_hook(root, head)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                (root / "hook-stdin.txt").read_text(encoding="utf-8").split(),
                ["refs/heads/feature", head, "refs/heads/feature", base],
            )

    def test_new_unrelated_branch_keeps_the_zero_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _git, _base, head = self._repo(root)
            proc = self._run_hook(root, head)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                (root / "hook-stdin.txt").read_text(encoding="utf-8").split(),
                ["refs/heads/feature", head, "refs/heads/feature", "0" * 40],
            )

    def test_other_remote_keeps_the_zero_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git, base, head = self._repo(root)
            git("update-ref", "refs/remotes/origin/main", base)
            proc = self._run_hook(root, head, remote="upstream")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                (root / "hook-stdin.txt").read_text(encoding="utf-8").split(),
                ["refs/heads/feature", head, "refs/heads/feature", "0" * 40],
            )


if __name__ == "__main__":
    unittest.main()


class PublicHistoryEmailExemption(unittest.TestCase):
    def test_exemption_covers_only_the_listed_commit_email(self):
        zero = "0" * 40
        # Drop inherited GIT_* repository variables so every git call here
        # addresses only the temporary repository.
        inherited_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        with mock.patch.dict(os.environ, inherited_env, clear=True), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            address = "person" + "@" + "synthetic-" + "corp.io"
            env = {"GIT_AUTHOR_NAME": "Test", "GIT_COMMITTER_NAME": "Test",
                   "GIT_AUTHOR_EMAIL": address, "GIT_COMMITTER_EMAIL": address,
                   "PATH": os.environ["PATH"], "HOME": tmp}
            subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=env)
            (root / "notes.txt").write_text("clean start\n", encoding="utf-8")
            subprocess.run(["git", "add", "notes.txt"], cwd=root, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True, env=env)
            first = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            private_ip = "10." + "20.30.40"
            (root / "notes.txt").write_text(f"host {private_ip}\n", encoding="utf-8")
            subprocess.run(["git", "add", "notes.txt"], cwd=root, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "second"], cwd=root, check=True, env=env)
            second = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            updates = [("refs/heads/export", second, "refs/heads/export", zero)]

            findings, _ = check_hygiene.scan_push(root, updates, [])
            rules = {finding.rule for finding in findings}
            self.assertIn("pii.email", rules)
            self.assertIn("pii.private-ip", rules)

            with mock.patch.object(check_hygiene, "PUBLIC_HISTORY_EMAIL_EXEMPTIONS", frozenset({first})):
                findings, _ = check_hygiene.scan_push(root, updates, [])
            rules = {finding.rule for finding in findings}
            self.assertIn("pii.email", rules, "only commits in the exemption list may skip the email finding")
            self.assertIn("pii.private-ip", rules)

            with mock.patch.object(check_hygiene, "PUBLIC_HISTORY_EMAIL_EXEMPTIONS", frozenset({first, second})):
                findings, _ = check_hygiene.scan_push(root, updates, [])
            rules = {finding.rule for finding in findings}
            self.assertNotIn("pii.email", rules)
            self.assertIn("pii.private-ip", rules, "exemption must not hide content findings")


class GitleaksConfig(unittest.TestCase):
    def test_missing_scanner_fails_in_ci_and_warns_locally(self):
        from unittest import mock
        import io
        with mock.patch.object(check_hygiene.shutil, "which", return_value=None), \
                mock.patch.object(check_hygiene.sys, "stderr", new_callable=io.StringIO) as output:
            with mock.patch.dict(check_hygiene.os.environ, {"CI": "true"}):
                self.assertEqual(check_hygiene.run_gitleaks(Path.cwd(), "repo", []), 1)
            with mock.patch.dict(check_hygiene.os.environ, {"CI": ""}):
                self.assertEqual(check_hygiene.run_gitleaks(Path.cwd(), "repo", []), 0)
            self.assertIn("external secret scan was not run", output.getvalue())

    def test_directory_scan_uses_scoped_config_and_history_scans_do_not(self):
        from unittest import mock
        root = Path(tempfile.mkdtemp())
        (root / ".gitleaks-dir.toml").write_text("[extend]\nuseDefault = true\n")
        calls = []
        with mock.patch.object(check_hygiene.shutil, "which", return_value="/usr/bin/gitleaks"), \
                mock.patch.object(check_hygiene.subprocess, "run",
                                  side_effect=lambda cmd, check: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0)):
            check_hygiene.run_gitleaks(root, "repo", [])
            check_hygiene.run_gitleaks(root, "staged", [])
            check_hygiene.run_gitleaks(root, "push", ["a..b"])
        self.assertIn("--config", calls[0])
        self.assertTrue(all("--config" not in c for c in calls[1:]))
