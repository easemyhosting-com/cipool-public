# syntax=docker/dockerfile:1
# The static dashboard export is architecture-independent. Run Node on the builder's native platform.
FROM --platform=$BUILDPLATFORM node:26.13.1-alpine@sha256:6bd9ab43c0ec0190ca7b2d193906cb8b7edf6e7f4afa43ddeccd6452710bffb5 AS web
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN --mount=type=cache,id=cipool-npm,target=/root/.npm,sharing=locked \
    npm ci --no-audit --no-fund
COPY web/ ./
RUN mkdir -p ../cipool && NEXT_TELEMETRY_DISABLED=1 npm run build

FROM python:3.14-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d AS build
WORKDIR /src
COPY pyproject.toml LICENSE ./
COPY cipool/ ./cipool/
COPY --from=web /src/cipool/web_dist ./cipool/web_dist
RUN --mount=type=cache,id=cipool-pip,target=/root/.cache/pip,sharing=locked \
    python -m venv /opt/cipool && /opt/cipool/bin/pip install .

# Tailscale CLI only. tailscaled runs in a sidecar (see deploy/docker/compose.yaml); cipool reads its socket.
FROM tailscale/tailscale:v1.104.7@sha256:72c1e19e0aedca96b8533bbb0b4368564410ff20b17e53b804eb6c1f04a31be4 AS tailscale

FROM python:3.14-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d AS kubectl
ARG TARGETARCH
RUN <<'PYTHON'
#!/usr/local/bin/python
import hashlib
import os
import shutil
import urllib.request
from pathlib import Path

version = "v1.36.4"
arch = os.environ["TARGETARCH"]
checksums = {
    "amd64": "8b8f088da2dab964f853b38464033b1be15ede2839eca751482357c45abdd05a",
    "arm64": "0ecf44450ee6063bf19dd166a103ee6df4a9034455c2abce626e6eea657d73fb",
}
expected = checksums[arch]
binary = Path("/usr/local/bin/kubectl")
url = f"https://dl.k8s.io/release/{version}/bin/linux/{arch}/kubectl"
with urllib.request.urlopen(url, timeout=90) as response, binary.open("wb") as output:
    shutil.copyfileobj(response, output)
with binary.open("rb") as downloaded:
    if hashlib.file_digest(downloaded, "sha256").hexdigest() != expected:
        raise SystemExit(f"kubectl checksum mismatch for {version} {arch}")
binary.chmod(0o755)
PYTHON

FROM python:3.14-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates openssh-client openssl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 cipool \
    && useradd --uid 10001 --gid 10001 --create-home cipool \
    && install -d -m 0700 -o cipool -g cipool /data /home/cipool/.ssh
COPY --from=tailscale /usr/local/bin/tailscale /usr/local/bin/tailscale
COPY --from=kubectl /usr/local/bin/kubectl /usr/local/bin/kubectl
COPY --from=build /opt/cipool /opt/cipool
# OpenSSH ignores the whole client config if this file is group- or world-writable, so the mode must not
# depend on the build host's umask.
COPY --chmod=0644 deploy/container-ssh.conf /etc/ssh/ssh_config.d/90-cipool.conf
ENV PATH="/opt/cipool/bin:$PATH" \
    HOME=/home/cipool \
    CIPOOL_HOME=/data \
    CIPOOL_APP_DIR=/data/app \
    CIPOOL_CONFIG=/etc/cipool/config.toml \
    CIPOOL_TAILSCALE_SELF_WORKER=0 \
    CIPOOL_SSH_IDENTITY=/run/cipool/ssh/id_ed25519 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 10001:10001
ENTRYPOINT ["cipool"]
CMD ["serve"]
