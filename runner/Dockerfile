# CIPool default runner image: GitHub's official actions-runner image plus one file,
# /usr/local/bin/cipool-runner, which reads the JIT config from stdin (see docs/DOCKER.md#runner-image).
#
# The base is pinned by version tag AND by the digest of its multi-arch index. Bump both together:
#   docker buildx imagetools inspect ghcr.io/actions/actions-runner:<version>
# The weekly runner-image workflow compares RUNNER_VERSION with the latest actions/runner release.
ARG RUNNER_VERSION=2.338.2
ARG RUNNER_BASE_DIGEST=sha256:6d0b2d80d80f143f77dcb676e50920100bbb547e39e883454d57f45ab8c31300

FROM ghcr.io/actions/actions-runner:${RUNNER_VERSION}@${RUNNER_BASE_DIGEST} AS runtime

ARG RUNNER_VERSION
LABEL org.opencontainers.image.title="cipool-runner" \
      org.opencontainers.image.description="GitHub actions-runner with a stdin JIT entrypoint for CIPool" \
      org.opencontainers.image.version="${RUNNER_VERSION}" \
      io.cipool.runner-version="${RUNNER_VERSION}"

COPY --chown=root:root --chmod=0755 cipool-runner /usr/local/bin/cipool-runner

# Read-only root support ([runner] read_only_root, docs/DOCKER.md#runner-hardening). The listener writes the decoded
# JIT config to .runner, .credentials and .credentials_rsaparams in its install directory (/home/runner), which a
# read-only root cannot hold, and a mount over /home/runner would hide bin/ and externals/. Those three names are
# therefore symlinks into .cipool/, where the controller mounts a small tmpfs; cipool-runner creates the targets.
# _work (workspace, _temp, _actions, _tool), _diag (runner logs) and _home (HOME under a read-only root) are the
# other mount points. Without read_only_root they are ordinary directories in the container's writable layer.
USER root
RUN set -eu; cd /home/runner; \
    mkdir .cipool _work _diag _home; \
    for f in .runner .credentials .credentials_rsaparams; do ln -s ".cipool/$f" "$f"; done; \
    chown -h 1001:1001 .cipool _work _diag _home .runner .credentials .credentials_rsaparams; \
    chmod 0700 .cipool _home

# The base image already ends with USER runner (uid 1001). Restate it so a base change cannot silently make
# the image root. The controller passes --user from [runner] uid/gid, which must match (1001:1001).
USER 1001:1001
WORKDIR /home/runner
ENTRYPOINT ["/usr/local/bin/cipool-runner"]

# Test-only image for runner/test/smoke.sh: replaces the runner listener with a stub that checks what it received.
# Build it with --target smoke. It is never pushed.
FROM runtime AS smoke
COPY --chown=root:root --chmod=0755 test/stub-listener.sh /home/runner/bin/Runner.Listener

# Default target: the published image. Keep this stage last.
FROM runtime AS release
