#!/usr/bin/env python3
"""Scan cipool for accidental secrets, PII, and private environment details.

Designed to run locally via git hooks (pre-commit / pre-push), from the command
line as a linter, and in CI without third-party dependencies. Never prints
matched secret or PII values verbatim in diagnostics.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys


ZERO_SHA = "0" * 40

# Commits already published on the public main branch whose author or committer
# address was published before this rule. Each entry exempts only the pii.email
# metadata finding for that exact commit. Content, secret, local-pattern and
# other metadata checks still apply to these commits and to all new history.
PUBLIC_HISTORY_EMAIL_EXEMPTIONS = frozenset({
    "b2b27594c6ce8b9dc5366f3a40e93684c9ee3345",
    "f9d88e92f282bd84c06452da0daf79ba49e7b52e",
    "214d314bfc6ea8fe949ccf14155d6cd48f13b013",
    "55c2ddde9bcfa5c8c9b8de9cc8b4c8edee77caea",
})
ALLOW_MARKER = "hygiene: allow"

ALLOWED_CONFIG_TOML = {
    "deploy/config.example.toml",
    "deploy/kubernetes/config.example.toml",
}

ALLOWED_HOME_DIRS = {
    "/home/ci",
    "/home/cipool",
    "/home/runner",
    "/home/ubuntu",
    "/home/user",
    "/users/alice",
    "/users/bob",
    "/users/user",
    "/users/you",
}

SAFE_EMAIL_DOMAINS = {
    "example.com",
    "example.net",
    "example.org",
    "example.test",
    "localhost",
    "users.noreply.github.com",
}
# GitHub commits web merges as "GitHub <noreply@github.com>" and Dependabot signs
# off as "support@github.com"; both are role addresses that identify no person.
SAFE_EMAILS = {"noreply@github.com", "support@github.com"}


@dataclass(frozen=True)
class Finding:
    location: str
    rule: str
    message: str


@dataclass(frozen=True)
class PatternRule:
    rule: str
    message: str
    regex: re.Pattern[str]


SECRET_RULES = (
    PatternRule(
        "secret.private-key",
        "Private key block detected",
        re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
    ),
    PatternRule(
        "secret.github-token",
        "GitHub token pattern detected",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    ),
    PatternRule(
        "secret.aws-key",
        "AWS access key ID pattern detected",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ),
    PatternRule(
        "secret.api-key",
        "API secret key prefix detected",
        re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b|\bxox[baprs]-[A-Za-z0-9-]{10,}\b|\bAIza[0-9A-Za-z_-]{35}\b"),
    ),
    PatternRule(
        "secret.bearer-token",
        "Hardcoded Bearer token detected",
        re.compile(r"Authorization\s*:\s*Bearer\s+[A-Za-z0-9._~+/-]{20,}", re.IGNORECASE),
    ),
)

TAILNET_CGNAT_RE = re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")
RFC1918_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
)
TAILNET_DNS_RE = re.compile(r"\b([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.ts\.net)\b", re.IGNORECASE)
HOME_PATH_RE = re.compile(r"(?:(/Users/[A-Za-z0-9._-]+)|(/home/[A-Za-z0-9._-]+)|(C:\\Users\\[A-Za-z0-9._-]+))")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
# Shortest text any PII rule above can match: a six-character e-mail (one character, "@", one character, a dot
# and a two-letter domain). IPs, tailnet names and home paths are longer.
MIN_PII_LENGTH = 6


def is_forbidden_path(rel_path: str) -> str | None:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    p = PurePosixPath(norm)
    name = p.name
    lower = name.lower()

    if norm in ALLOWED_CONFIG_TOML:
        return None
    if lower == ".env" or (lower.startswith(".env.") and lower != ".env.example"):
        return "Sensitive dotenv file must not be tracked or pushed"
    if lower == ".hygiene-local-patterns":
        return "Private hygiene patterns must stay outside version control"
    if any(part == "tokens" for part in p.parts[:-1]):
        return "Token directory artifact must not be tracked or pushed"
    if lower == "config.toml":
        return "Live config.toml must stay outside the repository (use *.example.toml)"
    if lower == "app.json":
        return "GitHub App credential file app.json must not be tracked or pushed"
    if lower.endswith((".pem", ".key", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3")):
        return f"Sensitive key/database file ({p.suffix}) must not be tracked or pushed"
    if re.search(r"(?:^|[._-])(?:db|sqlite|sqlite3)-(?:wal|shm)$", lower):
        return "SQLite WAL/SHM file must not be tracked or pushed"
    if lower == "known_hosts" or lower.startswith(("id_ed25519", "id_rsa", "id_ecdsa", "id_dsa")):
        return "SSH key or known_hosts file must not be tracked or pushed"
    if "kubeconfig" in lower and not lower.endswith((".example", ".md")):
        return "Kubeconfig file must not be tracked or pushed"
    return None


def load_custom_patterns(repo_root: Path, extra_paths: list[Path]) -> list[tuple[str, re.Pattern[str]]]:
    candidates: list[Path] = []
    env_file = os.environ.get("CIPOOL_HYGIENE_PATTERNS_FILE")
    if env_file:
        candidates.append(Path(env_file).expanduser())
    candidates.append(repo_root / ".hygiene-local-patterns")
    candidates.append(Path.home() / ".config" / "cipool" / "hygiene-patterns.txt")
    candidates.extend(extra_paths)

    compiled: list[tuple[str, re.Pattern[str]]] = []
    seen_files: set[Path] = set()
    for path in candidates:
        resolved = path.expanduser()
        if resolved in seen_files or not resolved.is_file():
            continue
        seen_files.add(resolved)
        for lineno, raw in enumerate(resolved.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            label = f"local-pattern:{resolved.name}:{lineno}"
            if line.startswith("re:"):
                compiled.append((label, re.compile(line[3:], re.IGNORECASE)))
            else:
                compiled.append((label, re.compile(re.escape(line), re.IGNORECASE)))
    return compiled


def scan_path(path: str, custom: list[tuple[str, re.Pattern[str]]]) -> list[Finding]:
    findings = scan_line("Git path", path, custom, allow_marker=False)
    issue = is_forbidden_path(path)
    if issue:
        findings.append(Finding(redact_location(path, custom), "path.forbidden", issue))
    return findings


def scan_line(
    location: str,
    line: str,
    custom_patterns: list[tuple[str, re.Pattern[str]]],
    *,
    allow_marker: bool = True,
) -> list[Finding]:
    location = redact_location(location, custom_patterns)
    findings: list[Finding] = []
    for rule in SECRET_RULES:
        if rule.regex.search(line):
            findings.append(Finding(location, rule.rule, rule.message))
    for label, pattern in custom_patterns:
        if pattern.search(line):
            findings.append(Finding(location, label, "Local private deny-list pattern matched"))
    if allow_marker and ALLOW_MARKER in line:
        return findings
    if TAILNET_CGNAT_RE.search(line):
        findings.append(Finding(location, "pii.tailnet-ip", "Tailscale CGNAT IPv4 address detected"))
    if RFC1918_RE.search(line):
        findings.append(Finding(location, "pii.private-ip", "RFC1918 private IPv4 address detected"))
    for match in TAILNET_DNS_RE.finditer(line):
        host = match.group(1).lower()
        if host != "example.ts.net" and not host.endswith(".example.ts.net") and host != "host.ts.net":
            findings.append(Finding(location, "pii.tailnet-host", "Tailnet .ts.net hostname detected"))
            break
    for match in HOME_PATH_RE.finditer(line):
        path_val = (match.group(1) or match.group(2) or match.group(3) or "").lower()
        if path_val not in ALLOWED_HOME_DIRS:
            findings.append(Finding(location, "pii.home-path", "Local user home path detected"))
            break
    for match in EMAIL_RE.finditer(line):
        domain = match.group(1).lower()
        if (domain in SAFE_EMAIL_DOMAINS or match.group(0).lower() in SAFE_EMAILS
                or domain.endswith(".test") or domain.endswith(".example")):
            continue
        findings.append(Finding(location, "pii.email", "Email address detected"))
        break
    return findings


def redact_location(location: str, custom_patterns: list[tuple[str, re.Pattern[str]]]) -> str:
    """Keep paths readable without echoing any matched private value."""
    patterns = [rule.regex for rule in SECRET_RULES]
    patterns.extend((
        TAILNET_CGNAT_RE,
        RFC1918_RE,
        TAILNET_DNS_RE,
        HOME_PATH_RE,
        EMAIL_RE,
    ))
    patterns.extend(pattern for _label, pattern in custom_patterns)
    for pattern in patterns:
        location = pattern.sub("[redacted]", location)
    return location


def scan_text(
    rel_path: str,
    data: bytes,
    custom_patterns: list[tuple[str, re.Pattern[str]]],
    *,
    prefix: str = "",
) -> list[Finding]:
    findings = scan_path(rel_path, custom_patterns)
    location = prefix + rel_path
    if data.startswith(b"SQLite format 3\x00"):
        findings.append(Finding(redact_location(location, custom_patterns), "secret.sqlite", "SQLite database detected"))
    text = data.decode("utf-8", errors="replace")
    if b"\x00" in data:
        # Binary assets can carry recognizable plaintext secrets and private strings.
        # Apply these rules without interpreting arbitrary byte sequences as PII.
        location = redact_location(location, custom_patterns)
        for rule in SECRET_RULES:
            if rule.regex.search(text):
                findings.append(Finding(location, rule.rule, rule.message))
        for label, pattern in custom_patterns:
            if pattern.search(text):
                findings.append(Finding(location, label, "Local private deny-list pattern matched"))
        # A NUL must not switch off PII rules for readable text around it: scan each NUL-separated run that is
        # valid UTF-8 with no other control characters, line by line.
        # Each distinct segment is scanned once, so UTF-16 text with a NUL after every character stays cheap.
        # Segments shorter than the shortest PII match (MIN_PII_LENGTH) get only the deny-list patterns, which
        # may be anchored and so match a short segment that the whole-file search above missed.
        for segment in dict.fromkeys(data.split(b"\x00")):
            try:
                readable = segment.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if not readable.strip() or any(ord(c) < 32 and c not in "\t\n\r" for c in readable):
                continue
            if len(segment) < MIN_PII_LENGTH:
                for line in readable.splitlines():
                    for label, pattern in custom_patterns:
                        finding = Finding(location, label, "Local private deny-list pattern matched")
                        if pattern.search(line) and finding not in findings:
                            findings.append(finding)
                continue
            for line in readable.splitlines():
                for finding in scan_line(location, line, custom_patterns):
                    if finding not in findings:
                        findings.append(finding)
        return findings
    for lineno, line in enumerate(text.splitlines(), 1):
        findings.extend(scan_line(f"{location}:{lineno}", line, custom_patterns))
    return findings


def run_git(repo_root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        check=check,
    )


def scan_repo(
    repo_root: Path,
    custom_patterns: list[tuple[str, re.Pattern[str]]],
    include_untracked: bool = True,
) -> list[Finding]:
    findings: list[Finding] = []
    tracked = run_git(repo_root, "ls-files", "-z").stdout.split(b"\x00")
    paths = [p.decode("utf-8", errors="replace") for p in tracked if p]
    if include_untracked:
        untracked = run_git(repo_root, "ls-files", "--others", "--exclude-standard", "-z").stdout.split(b"\x00")
        paths.extend(p.decode("utf-8", errors="replace") for p in untracked if p)
    for rel_path in sorted(set(paths)):
        full = repo_root / rel_path
        if not full.is_file() or full.is_symlink():
            continue
        findings.extend(scan_text(rel_path, full.read_bytes(), custom_patterns))
    return findings


def scan_staged(repo_root: Path, custom_patterns: list[tuple[str, re.Pattern[str]]]) -> list[Finding]:
    findings: list[Finding] = []
    names = run_git(repo_root, "diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z").stdout.split(b"\x00")
    for raw_name in names:
        if not raw_name:
            continue
        rel_path = raw_name.decode("utf-8", errors="replace")
        blob = run_git(repo_root, "show", f":0:{rel_path}").stdout
        findings.extend(scan_text(rel_path, blob, custom_patterns))
    return findings


def scan_tree(repo_root: Path, tree_ref: str, custom_patterns: list[tuple[str, re.Pattern[str]]]) -> list[Finding]:
    findings: list[Finding] = []
    files = run_git(repo_root, "ls-tree", "-r", "-z", "--name-only", tree_ref).stdout.split(b"\x00")
    for raw_name in files:
        if not raw_name:
            continue
        rel_path = raw_name.decode("utf-8", errors="replace")
        blob = run_git(repo_root, "show", f"{tree_ref}:{rel_path}").stdout
        findings.extend(scan_text(rel_path, blob, custom_patterns))
    return findings


def scan_push(
    repo_root: Path,
    updates: list[tuple[str, str, str, str]],
    custom_patterns: list[tuple[str, re.Pattern[str]]],
) -> tuple[list[Finding], list[str]]:
    findings: list[Finding] = []
    commit_ranges: list[str] = []
    seen_trees: set[str] = set()
    for _local_ref, local_sha, remote_ref, remote_sha in updates:
        if local_sha == ZERO_SHA:
            continue
        findings.extend(scan_line("Outgoing ref", remote_ref, custom_patterns, allow_marker=False))
        if run_git(repo_root, "cat-file", "-t", local_sha).stdout.strip() == b"tag":
            tag = run_git(repo_root, "cat-file", "tag", local_sha).stdout.decode("utf-8", errors="replace")
            findings.extend(scan_metadata("Annotated tag", tag, custom_patterns))
        if remote_sha == ZERO_SHA:
            # A new destination may not share any history. Do not exclude
            # unrelated remote-tracking branches from its exported history.
            rev_args = [local_sha]
            range_desc = local_sha
        else:
            rev_args = [f"{remote_sha}..{local_sha}"]
            range_desc = f"{remote_sha}..{local_sha}"
        commit_ranges.append(range_desc)
        commits = run_git(repo_root, "rev-list", *rev_args).stdout.decode("utf-8", errors="replace").split()
        for commit in commits:
            raw = run_git(repo_root, "show", "-s", "--format=%an <%ae>%n%cn <%ce>%n%B", commit).stdout
            commit_findings = scan_metadata(f"{commit[:8]}:commit", raw.decode("utf-8", errors="replace"), custom_patterns)
            if commit in PUBLIC_HISTORY_EMAIL_EXEMPTIONS:
                commit_findings = [finding for finding in commit_findings if finding.rule != "pii.email"]
            findings.extend(commit_findings)
            paths = run_git(repo_root, "diff-tree", "--root", "-m", "-r", "--no-commit-id",
                            "--name-only", "--diff-filter=ACMRT", "-z", commit).stdout
            for path in set(paths.split(b"\x00")) - {b""}:
                name = path.decode("utf-8", errors="replace")
                blob = run_git(repo_root, "show", f"{commit}:{name}").stdout
                findings.extend(scan_text(name, blob, custom_patterns, prefix=f"{commit[:8]}:"))
        if local_sha not in seen_trees:
            seen_trees.add(local_sha)
            findings.extend(scan_tree(repo_root, local_sha, custom_patterns))
    return findings, commit_ranges


def scan_metadata(location: str, text: str, custom: list[tuple[str, re.Pattern[str]]]) -> list[Finding]:
    return [finding for line in text.splitlines()
            for finding in scan_line(location, line, custom, allow_marker=False)]


def run_gitleaks(repo_root: Path, mode: str, commit_ranges: list[str]) -> int:
    if shutil.which("gitleaks") is None:
        print("gitleaks unavailable: external secret scan was not run", file=sys.stderr)
        return 1 if os.environ.get("CI") else 0
    if mode == "staged":
        cmd = ["gitleaks", "git", "--staged", "--no-banner", "--redact", str(repo_root)]
        return subprocess.run(cmd, check=False).returncode
    if mode == "repo":
        cmd = ["gitleaks", "dir", "--no-banner", "--redact"]
        # The directory scan skips generated, gitignored build output. History scans keep the defaults.
        dir_config = repo_root / ".gitleaks-dir.toml"
        if dir_config.is_file():
            cmd += ["--config", str(dir_config)]
        return subprocess.run(cmd + [str(repo_root)], check=False).returncode
    if mode == "push":
        rc = 0
        for rev_range in commit_ranges:
            cmd = ["gitleaks", "git", "--no-banner", "--redact", f"--log-opts={rev_range}", str(repo_root)]
            res = subprocess.run(cmd, check=False).returncode
            if res != 0:
                rc = res
        return rc
    return 0


def install_hooks(repo_root: Path) -> None:
    hooks_src = repo_root / ".githooks"
    hooks_dst = repo_root / ".git" / "hooks"
    if not hooks_src.is_dir() or not hooks_dst.is_dir():
        raise SystemExit("Expected .githooks/ and .git/hooks/ inside the repository")
    for name in ("pre-commit", "commit-msg", "pre-push"):
        src = hooks_src / name
        dst = hooks_dst / name
        shutil.copy2(src, dst)
        mode = dst.stat().st_mode
        dst.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def parse_push_stdin(raw: str) -> list[tuple[str, str, str, str]]:
    updates: list[tuple[str, str, str, str]] = []
    for line in raw.splitlines():
        parts = line.strip().split()
        if len(parts) == 4:
            updates.append((parts[0], parts[1], parts[2], parts[3]))
    return updates


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check cipool for PII and secrets.")
    parser.add_argument(
        "--mode",
        choices=("repo", "staged", "push", "commit-msg"),
        default="repo",
        help="Scan full repo (default), staged index, or pre-push commit range.",
    )
    parser.add_argument(
        "--message-file", type=Path, help="Git commit message file supplied to the commit-msg hook."
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root path (defaults to current git top-level).",
    )
    parser.add_argument(
        "--tracked-only",
        action="store_true",
        help="In repo mode, ignore untracked files.",
    )
    parser.add_argument(
        "--no-gitleaks",
        action="store_true",
        help="Skip invoking gitleaks even if installed.",
    )
    parser.add_argument(
        "--extra-patterns",
        action="append",
        default=[],
        help="Additional newline-delimited pattern file to check.",
    )
    parser.add_argument(
        "--install-hooks",
        action="store_true",
        help="Install the repository hygiene hooks into .git/hooks/ and exit.",
    )
    args = parser.parse_args(argv)

    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else Path(
            subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip()
        ).resolve()
    )

    if args.install_hooks:
        install_hooks(repo_root)
        print("Installed pre-commit, commit-msg, and pre-push hygiene hooks into .git/hooks/")
        return 0

    custom = load_custom_patterns(repo_root, [Path(p) for p in args.extra_patterns])
    commit_ranges: list[str] = []

    if args.mode == "repo":
        findings = scan_repo(repo_root, custom, include_untracked=not args.tracked_only)
    elif args.mode == "staged":
        findings = scan_staged(repo_root, custom)
    elif args.mode == "commit-msg":
        if not args.message_file:
            parser.error("--message-file is required in commit-msg mode")
        findings = scan_metadata("Commit message", args.message_file.read_text(encoding="utf-8"), custom)
        for identity in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
            raw = run_git(repo_root, "var", identity).stdout.decode("utf-8", errors="replace")
            findings.extend(scan_metadata(identity, raw, custom))
    else:
        updates = parse_push_stdin(sys.stdin.read())
        if not updates:
            findings = scan_repo(repo_root, custom, include_untracked=False)
        else:
            findings, commit_ranges = scan_push(repo_root, updates, custom)

    # Deduplicate while preserving deterministic order.
    deduped = list(dict.fromkeys(findings))
    for item in deduped:
        print(f"FAIL {item.location} [{item.rule}]: {item.message}", file=sys.stderr)

    gitleaks_rc = 0 if args.no_gitleaks else run_gitleaks(repo_root, args.mode, commit_ranges)
    if deduped or gitleaks_rc != 0:
        print(
            "Hygiene check failed: remove secrets, private network details, or PII before committing/pushing.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
