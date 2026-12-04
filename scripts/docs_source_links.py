#!/usr/bin/env python3
"""Check and rewrite docs links that point into repository sources.

Markdown keeps relative links such as ``../cipool/cli.py#L311`` so they keep
working on GitHub. The published site has no source tree, so those links need
a public base URL when the site is built. This script hard-codes no repository
URL: the base comes from the CIPOOL_SOURCE_BASE_URL environment variable.

Commands:

  check
      For every docs/*.md link that leaves docs/, verify the target is a file
      in the repository and that any #L<n> anchor is within the file. Exit 1
      on any problem. Works offline.

  rewrite SITE_DIR [--require-base]
      After `zensical build`, rewrite such links in the built HTML to
      $CIPOOL_SOURCE_BASE_URL/<repository path>#<anchor>. With the variable
      unset, links are left unchanged and counted. --require-base exits 1 in
      that case, so a publish step can refuse to deploy with dead links.

Standard library only.
"""

import argparse
import html
import os
import posixpath
import re
import sys
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

REPO = Path(__file__).resolve().parent.parent
MD_LINK_RE = re.compile(r"\]\(([^)\s]+)\)")
# Reference-style definitions: "[label]: target" at the start of a line (optionally in angle brackets).
MD_REF_DEF_RE = re.compile(r"^ {0,3}\[[^\]]+\]:[ \t]*<?([^\s>]+)>?", re.MULTILINE)
HTML_HREF_RE = re.compile(r'href="([^"]+)"')
LINE_ANCHOR_RE = re.compile(r"^L(\d+)(?:-L(\d+))?$")


def relative_link(target):
    link = urlsplit(target)
    path = unquote(link.path)
    if path and not path.startswith("/") and not (link.scheme or link.netloc):
        return link._replace(path=path)
    return None


def check(repo: Path, docs: Path) -> int:
    docs_root = docs.resolve()
    repo_root = repo.resolve()
    line_counts: dict[Path, int] = {}
    total = 0
    problems: list[str] = []
    files_with_links: set[str] = set()

    for md in sorted(docs.rglob("*.md")):
        text = md.read_text(encoding="utf-8")
        rel_md = md.relative_to(repo).as_posix()
        matches = sorted([*MD_LINK_RE.finditer(text), *MD_REF_DEF_RE.finditer(text)], key=lambda m: m.start())
        for match in matches:
            target = match.group(1)
            link = relative_link(target)
            if link is None:
                continue
            resolved = (md.parent / link.path).resolve()
            if resolved.is_relative_to(docs_root):
                continue  # a page inside the site; zensical checks these

            total += 1
            files_with_links.add(rel_md)
            lineno = text.count("\n", 0, match.start()) + 1
            where = f"{rel_md}:{lineno}"

            if not resolved.is_relative_to(repo_root):
                problems.append(f"{where}: {target} resolves outside the repository")
                continue
            if not resolved.is_file():
                problems.append(f"{where}: {target} is not a file in the repository")
                continue
            anchor_match = LINE_ANCHOR_RE.fullmatch(link.fragment)
            if anchor_match:
                if resolved not in line_counts:
                    line_counts[resolved] = len(
                        resolved.read_text(encoding="utf-8", errors="replace").splitlines()
                    )
                start = int(anchor_match.group(1))
                end = int(anchor_match.group(2) or start)
                if not (1 <= start <= end <= line_counts[resolved]):
                    problems.append(
                        f"{where}: {target} is outside the file "
                        f"({line_counts[resolved]} lines)"
                    )

    print(f"source links leaving docs/: {total} in {len(files_with_links)} file(s)")
    for problem in problems:
        print(f"PROBLEM {problem}")
    print(f"problems: {len(problems)}")
    return 1 if problems else 0


def source_file(repo: Path, repo_path: str) -> str | None:
    """The repository file a built link points at, or None.

    Zensical turns links to Markdown files into page routes: ``../AGENTS.md`` is emitted as ``AGENTS/`` and
    ``../README.md`` as the directory itself, so a route is mapped back to ``NAME.md`` or ``README.md``.
    """
    candidates = [repo_path]
    if repo_path == "" or repo_path.endswith("/"):
        stem = repo_path.rstrip("/")
        candidates = ([stem + ".md"] if stem else []) + [repo_path + "README.md", repo_path + "index.md"]
    for candidate in candidates:
        target = (repo / candidate).resolve()
        if target.is_relative_to(repo) and target.is_file():
            return candidate
    return None


def rewrite(repo: Path, site: Path, require_base: bool) -> int:
    base = os.environ.get("CIPOOL_SOURCE_BASE_URL", "").strip().rstrip("/")
    source_url = urlsplit(base)
    if base and (source_url.scheme not in ("https", "http") or not source_url.hostname
                 or source_url.username is not None or source_url.query or source_url.fragment):
        print("CIPOOL_SOURCE_BASE_URL must be an HTTP(S) source URL without credentials, query or fragment",
              file=sys.stderr)
        return 2
    if not (site / "index.html").is_file():
        print("Build the docs site before rewriting source links", file=sys.stderr)
        return 2
    if require_base and not base:
        print("Set CIPOOL_SOURCE_BASE_URL to the public source base", file=sys.stderr)
        return 1

    rewritten = 0
    unchanged = 0
    problems: list[str] = []
    updates: dict[Path, str] = {}
    for page in sorted(site.rglob("*.html")):
        rel_dir = page.parent.relative_to(site).as_posix()
        page_dir = "" if rel_dir == "." else rel_dir
        text = page.read_text(encoding="utf-8")

        def replace(match: re.Match) -> str:
            nonlocal rewritten, unchanged
            href = html.unescape(match.group(1))
            link = relative_link(href)
            if link is None:
                return match.group(0)
            resolved = posixpath.normpath(posixpath.join(page_dir, link.path))
            # The site directory sits at the repository root, so one leading
            # "../" from the site root points at the repository root.
            if resolved == "..":
                inside = ""  # the repository root itself, as Zensical emits a link to ../README.md
            elif resolved.startswith("../"):
                inside = resolved[3:] + ("/" if link.path.endswith("/") else "")
            else:
                return match.group(0)
            repo_path = source_file(repo, inside)
            if repo_path is None:
                problems.append(f"{page.relative_to(site).as_posix()}: {href}")
                return match.group(0)
            if not base:
                unchanged += 1
                return match.group(0)
            rewritten += 1
            destination = urlunsplit(source_url._replace(path=source_url.path + "/" + quote(repo_path),
                                                       query=link.query, fragment=link.fragment))
            return f'href="{html.escape(destination, quote=True)}"'

        new_text = HTML_HREF_RE.sub(replace, text)
        if new_text != text:
            updates[page] = new_text

    for entry in problems:
        print(f"INVALID SOURCE LINK {entry}")
    if problems:
        print(f"invalid source links: {len(problems)}")
        return 1
    for page, content in updates.items():
        page.write_text(content, encoding="utf-8")
    print(f"rewritten: {rewritten}")
    print(f"left unchanged (CIPOOL_SOURCE_BASE_URL unset): {unchanged}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, default=REPO)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="verify docs links that leave docs/")
    rw = sub.add_parser("rewrite", help="rewrite links in built HTML")
    rw.add_argument("site_dir", type=Path)
    rw.add_argument("--require-base", action="store_true")
    args = parser.parse_args()

    repo = args.repo.resolve()
    if args.command == "check":
        return check(repo, repo / "docs")
    return rewrite(repo, args.site_dir.resolve(), args.require_base)


if __name__ == "__main__":
    sys.exit(main())
