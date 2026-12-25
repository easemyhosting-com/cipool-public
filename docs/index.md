# CIPool

CIPool is a standalone controller that tracks GitHub Actions usage per account and routes opted-in private
repositories between GitHub-hosted runners and a shared pool of ephemeral Docker runners on your own machines.

Start in dry run: the controller reads usage and shows what it would route, without starting runners or changing
any repository.

- New here? Read [Onboarding](ONBOARDING.md), then the [user journeys](USER_JOURNEYS.md).
- Doing one task, such as adding a worker or going live? Pick a [guide](guides/index.md). Each says how far it has
  been verified.
- Commands, configuration and known limitations: [Reference](REFERENCE.md).
- Deploying the controller: [Docker Compose](DOCKER.md) or [Kubernetes](KUBERNETES.md).
- How it works and what it trusts: [Architecture](ARCHITECTURE.md) and the [threat model](security/THREAT_MODEL.md).
- Pick work from the [roadmap](ROADMAP.md) and find acceptance criteria in the [feature catalog](FEATURES.md).

The quickest start is the [five-minute dry run](https://github.com/easemyhosting-com/cipool-public#five-minute-dry-run)
in the project README, at the root of the repository. Commands, configuration
and limitations are in the [Reference](REFERENCE.md).
