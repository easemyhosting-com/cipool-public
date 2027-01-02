# Contributing to CIPool

Thank you for helping. CIPool is a self-hosted controller that routes opted-in private repositories between GitHub-hosted runners and a shared pool of ephemeral Docker runners. Changes that touch routing, billing, credentials or runner isolation need extra care, so read the notes below before you start.

## Before you start

- Read [AGENTS.md](AGENTS.md) for the product boundaries and the rules for operating the controller.
- Read the [README](README.md), [architecture](docs/ARCHITECTURE.md) and [threat model](docs/security/THREAT_MODEL.md) for the parts you plan to change.
- For security problems, do not open a public issue. Follow [SECURITY.md](SECURITY.md).

## Development setup

You need Python 3.11 or newer. The Python package has no required dependencies beyond the `cryptography`, OpenTelemetry and Prometheus client packages it declares.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
```

If you use [uv](https://docs.astral.sh/uv/), the checked-in `uv.lock` pins the runtime dependencies used by the tests:

```sh
uv sync --locked --python 3.11
uv run --frozen python -m unittest discover -s tests
```

Use `uv lock --check` to detect a stale lock without modifying it. When changing Python project dependencies or dependency metadata in `pyproject.toml`, refresh the lock with
`uv lock`, then validate it with `uv sync --locked --python 3.11` and the Python test command above. Review and include
the resulting `uv.lock` change with the dependency change. `pip install .` remains the supported path for users and
deployment. The lock covers the controller's runtime dependencies; the dashboard keeps `package-lock.json`.

The dashboard is a separate Node project. Use Node 24.22.1 (the version CI pins):

```sh
cd web && npm ci && npm test
```

The Linux cache policy tests need Bash 4 or newer and GNU coreutils. On macOS, install
`bash` and `coreutils` with Homebrew and put the Homebrew bin directory first on `PATH`.
The tests pick up `gdate` and `gsha256sum` without changing your system tools.

Run `actionlint -shellcheck= -pyflakes=` from the repository root to match the workflow syntax check
(actionlint 1.7.12). The dashboard job builds the export before installing the controller and compares
every exported file with the installed package using Python isolated mode.

Enable the repository hooks in your checkout. Run this once in every clone and worktree:

```sh
git config --local core.hooksPath .githooks
```

The `pre-commit` and `commit-msg` hooks run on each commit, and `pre-push` runs before each push. Fix any finding the hook reports; do not bypass the hook.

## Tests and checks

Run these before you open a pull request:

```sh
python -m unittest discover -s tests     # Python tests (simulated GitHub and machine I/O)
(cd web && npm test)                     # dashboard unit, contract and component tests
(cd web && npm run test:e2e)             # dashboard end-to-end tests in Chromium (see below)
python3 scripts/check_hygiene.py --mode repo
```

Project CI uses GitHub-hosted runners. It checks Python, the dashboard and Chromium journeys, shipped
configuration, Git history hygiene, documentation and container packaging. Pull requests also get
CodeQL and dependency review. Scheduled checks audit Python dependencies and rerun CodeQL.
Dependabot proposes updates for Python, npm, GitHub Actions and base images.

The Python static checks cover `cipool/bootstrap.py`, `cipool/capacity.py` and `cipool/preview.py`. Run the same checks as CI from the repository root
with uv and Node 24.22.1:

```sh
uvx ruff@0.17.7 check
uvx ruff@0.17.7 format --check
npx --yes --package pyright@1.1.414 pyright
```

Maintainers configure GitHub Pages to use GitHub Actions and run **Publish documentation** from `main`.
Image publication also runs on demand from `main`. See [the Docker guide](docs/DOCKER.md#published-image).

The end-to-end tests build the dashboard, start `tests/preview_dashboard.py fleet` (dry run, simulated GitHub and
machines, synthetic data) and drive it in Chromium through the real controller handler. Install the browser once with
`cd web && npx playwright install chromium`. Set `CIPOOL_PYTHON` to a Python 3.11+ interpreter with the controller's
dependencies installed (`pip install .`), and `CIPOOL_E2E_SKIP_BUILD=1` to reuse an existing build. The preview's
throwaway database goes under `~/.cache/cipool-e2e` (`$RUNNER_TEMP` in CI) and is removed afterwards. Reports and
traces stay in `web/playwright-report` and `web/test-results`, which Git ignores; they only ever hold synthetic data.

The Python tests use simulated GitHub and machine I/O. They do not prove that a change works against real GitHub, Docker or SSH hosts. Say which checks you ran and what you could not verify. Real-service checks are described in the [reference](docs/REFERENCE.md#items-to-verify-live-they-cannot-be-proven-without-real-github) and the roadmap.

## Privacy and secrets

Keep these out of repository files, file names, commit messages, author and committer metadata, and pull request text:

- tokens, keys, passwords and app credentials;
- personal information, real account names, real hostnames, IP addresses and domains;
- deployment identifiers, inventory and database contents.

Use synthetic examples such as `example-owner/example-repo` and `worker-1`. Private deny-list patterns belong outside Git, for example in `~/.config/cipool/hygiene-patterns.txt` or in a file named by `CIPOOL_HYGIENE_PATTERNS_FILE`. Do not commit `.hygiene-local-patterns`.

## Documentation moves with the code

A pull request that changes setup steps, commands, features or limitations must update the affected docs in the same pull request:

- [README.md](README.md), including its five-minute dry run
- [Reference](docs/REFERENCE.md) for commands, configuration and known limitations
- The [guide](docs/guides/index.md) for each affected task, including its "Verified on" note
- [User journeys](docs/USER_JOURNEYS.md)
- [Onboarding](docs/ONBOARDING.md)
- [Architecture](docs/ARCHITECTURE.md), including diagrams when components, trust boundaries, deployment shapes or external integrations change
- [Roadmap](docs/ROADMAP.md), including planned work and what still needs real-world verification

When a change affects security, also update the [threat model](docs/security/THREAT_MODEL.md) and record decisions in the roadmap's security section.

## Safety rules for the controller

- Start in dry run. Live mode needs a verified, digest-pinned, non-root runner image and owner approval. Do not enable live mode for testing.
- Pool only trusted workflows in opted-in private repositories. Preserve hosted fallback and drain behavior.
- Keep the dashboard bound to loopback and keep authentication in place for any remote access.
- Mark each feature as simulated, checked against code, or verified against a real service.

## Pull requests

- Keep pull requests small and focused on one change. Separate refactors from behavior changes.
- Use the pull request template and fill in the Verification section honestly.
- Add tests for behavior changes. Use synthetic fixtures only.
- Expect review from maintainers. Security-sensitive changes may take longer.
- Before merge, fix every valid finding from an independent review and from CI. Merge with rebase or fast-forward to keep each commit's author.
- For behaviour changes, write tests that fail without the change and say so in the Verification section. For documentation-only changes, say which checks apply instead.

## Conduct

Participation is governed by the [Code of Conduct](CODE_OF_CONDUCT.md).
