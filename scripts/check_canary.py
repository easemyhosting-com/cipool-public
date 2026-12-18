"""Compare a local Git revision with the single-workflow canary fixture. Never contact GitHub."""
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "canary.yml"
WORKFLOW = ".github/workflows/canary.yml"


def check(repository, revision):
    """Check the committed tree only. Remote refs, GitHub settings and queued jobs are out of scope."""
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
        raise ValueError("Supply the full reviewed commit ID in lowercase.")

    def git(*args):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "--no-lazy-fetch", "-C", str(repository), *args],
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            stderr=subprocess.DEVNULL,
        ).rstrip(b"\n")

    if git("rev-parse", "--show-prefix"):
        raise ValueError("Use the root of the fixture checkout.")
    if git("rev-parse", "--verify", "HEAD").decode() != revision:
        raise ValueError("HEAD differs from the reviewed revision.")
    expected = git("hash-object", "--no-filters", str(TEMPLATE))
    entry = b"100644 blob " + expected + b"\t" + WORKFLOW.encode() + b"\0"
    if git("ls-tree", "-r", "-z", "--full-tree", revision) != entry:
        raise ValueError("The commit must contain only the unmodified canary workflow as a regular file.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    parser.add_argument("revision", help="Full reviewed commit ID")
    args = parser.parse_args()
    try:
        check(args.repository, args.revision)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(str(exc) if isinstance(exc, ValueError) else "Cannot read the local Git fixture.", file=sys.stderr)
        return 1
    print("Local commit matches the canary fixture. Remote scope and live readiness remain unchecked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
