# Host-mode tools for the homelab-ops runner. Base is the pinned Gitea runner.
# That image is Alpine 3.24.1 and runs as root; the pod sets runAsUser 1000.
# python3 runs restart.py and velero.py. Alpine 3.24 ships ssh in
# openssh-client-default, which provides openssh-client.
#
# renovate: datasource=docker depName=docker.gitea.com/runner
ARG BASE_IMAGE=docker.gitea.com/runner:3.5.0@sha256:66b7da94dc7dcadb2e076bec6928221336a9a637196399281c4b766fe1288242
FROM ${BASE_IMAGE}

# renovate: datasource=repology depName=alpine_3_24/python3 versioning=loose
ARG PYTHON3_VERSION=3.14.11-r0
# renovate: datasource=repology depName=alpine_3_24/openssh-client-default versioning=loose
ARG OPENSSH_CLIENT_VERSION=10.3_p1-r2

RUN apk add --no-cache \
    "python3=${PYTHON3_VERSION}" \
    "openssh-client-default=${OPENSSH_CLIENT_VERSION}"
