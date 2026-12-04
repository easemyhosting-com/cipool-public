## Summary

<!-- What changes, and why. One focused change per pull request. -->

## Checklist

- [ ] Tests run: `python -m unittest discover -s tests` (and `cd web && npm test` if the dashboard changed)
- [ ] Hygiene run: `python3 scripts/check_hygiene.py --mode repo`
- [ ] Docs updated in this PR where affected: README, user journeys, onboarding, architecture (diagrams if components, trust boundaries, deployment shapes or integrations changed), roadmap
- [ ] Threat model and roadmap security section updated if this change affects security
- [ ] No secrets, personal information, real account names, real hostnames, IP addresses or domains in code, fixtures, logs, screenshots, commit metadata or this description
- [ ] Dry run remains the default; no live-mode behavior was enabled for testing

## Verification

Separate what was checked and how. Do not describe a simulated test as a real-service check.

- **Simulated tests** (fake GitHub, Docker or SSH I/O):
- **Checks run against the code** (lint, hygiene, type checks, manual review of the diff):
- **Real-service verification** (real GitHub, Docker, SSH or Tailscale hosts, with what was observed; write "none" if not done):
- **Not verified / still needs real-world checks** (link the roadmap item if one exists):
