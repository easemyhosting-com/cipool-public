# Security policy

## Reporting a vulnerability

Please report suspected vulnerabilities privately. Do not open a public issue, pull request or discussion for a security problem.

1. Open the repository's **Security** tab.
2. Choose **Report a vulnerability**. This uses GitHub private vulnerability reporting.
3. Describe the problem, the affected component and version or commit, and the steps to reproduce it.

Redact real tokens, hostnames, IP addresses, account names and database contents from your report. A minimal synthetic reproduction is enough.

## Supported versions

CIPool is pre-1.0. Only the latest commit on `main` receives security fixes. No older release line is maintained.

## Scope

Areas of particular interest:

- **Controller and dashboard.** Authentication and origin checks on writes, the loopback bind, and remote access through the documented SSH forwarding or authenticating proxy.
- **Dashboard and API authorization.** Requests that change routing, workers or repository admission without the required checks.
- **Runner isolation.** Escape from the ephemeral runner containers: non-root execution, `no-new-privileges`, no host mounts, no privileged mode, and the worker trust boundary (including rootless mode).
- **JIT token handling.** Exposure of just-in-time runner payloads or GitHub credentials through process arguments, environment variables, files, logs or the database. Credential files that other users can read.
- **Workflow admission.** Ways for an untrusted workflow, fork pull request or unverified repository to obtain pool runners.
- **Worker bootstrap and SSH.** Privilege escalation through the bootstrap script, or unintended access granted to the `cipool` login.

The [threat model](docs/security/THREAT_MODEL.md) describes the design, trust boundaries, known non-findings and open gaps. Please read it before reporting a gap it already lists, and say so if your finding changes one of its conclusions.

## What to expect

- We aim to acknowledge a report within 7 days.
- Fixing is best effort. We will keep you informed, credit you if you want credit, and coordinate disclosure with you before publishing details.
