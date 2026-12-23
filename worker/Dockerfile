# Outbound worker image (docs/OUTBOUND_WORKERS.md): the CIPool runner image plus the worker's own three scripts. The
# same image runs the agent, the gateway and the runner containers. Build it from the repository root:
#   docker build -f worker/Dockerfile --build-arg RUNNER_IMAGE=ghcr.io/OWNER/REPOSITORY-runner@sha256:DIGEST .
ARG RUNNER_IMAGE
FROM ${RUNNER_IMAGE}
ARG RUNNER_IMAGE
# Reported to the controller, which gives jobs only to a worker built on its own [runner] image.
ENV CIPOOL_RUNNER_IMAGE=${RUNNER_IMAGE}
USER root
# The runner container's first process runs in a copy of bash that its user may run but not read. The kernel then keeps
# every process of that user, so any job, from tracing it or opening its memory and descriptors (ptrace(2), "dumpable").
RUN install -m 0711 -o root -g root /bin/bash /usr/local/bin/cipool-supervisor-sh
RUN install -d -m 0755 /usr/local/lib/cipool-worker && install -d -o 1001 -g 1001 -m 0700 /state \
    && python3 -I -c 'import cryptography'
COPY --chown=root:root --chmod=0644 cipool/workerlink.py worker/agent.py worker/gateway.py /usr/local/lib/cipool-worker/
COPY --chown=root:root --chmod=0755 worker/runner-entry /usr/local/bin/cipool-worker-runner
USER 1001:1001
