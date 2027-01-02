# Go toolchain for the project-box worker. Base is the pinned agent-box image.
# Go version and sha256 come from hosts/group_vars/all/versions.yaml via the
# project-box workflow. The agent-box image itself stays without Go.
#
# renovate: datasource=docker depName=harbor.clt.milco.casa/homelab/agent-box
ARG BASE_IMAGE=harbor.clt.milco.casa/homelab/agent-box:2026.12.04-3564be9-202612270228@sha256:14c2d4d74236c378e69b1a028ff7346a36c2784fd7bb9e9039b176e1c1b86f58
FROM ${BASE_IMAGE}

ARG GO_VERSION
ARG GO_SHA256

USER 0
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

RUN set -eux; \
    test -n "$GO_VERSION" -a -n "$GO_SHA256"; \
    cd /tmp; \
    curl -fsSLo go.tgz "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz"; \
    echo "${GO_SHA256}  go.tgz" | sha256sum -c; \
    tar -C /usr/local -xzf go.tgz; \
    rm -f go.tgz; \
    /usr/local/go/bin/go version

ENV PATH="/usr/local/go/bin:${PATH}" \
    GOTOOLCHAIN=local \
    GOPATH=/workspace/.go \
    GOCACHE=/workspace/.cache/go-build \
    GOFLAGS=-modcacherw \
    GOPROXY=https://proxy.golang.org \
    GOSUMDB=sum.golang.org \
    GOPRIVATE=git.clt.milco.casa

# Debian trixie ffmpeg. The project-box image is python:3.12-slim-trixie.
# renovate: datasource=deb depName=ffmpeg registryUrl=https://deb.debian.org/debian suite=trixie
ARG FFMPEG_VERSION=7:7.1.6-0+deb13u1
RUN apt-get update \
    && apt-get install -y --no-install-recommends "ffmpeg=${FFMPEG_VERSION}" \
    && rm -rf /var/lib/apt/lists/* \
    && ffmpeg -version | head -n 1

# Debian trixie git-lfs. System filters so uid 10001 clones fetch LFS content.
# renovate: datasource=deb depName=git-lfs registryUrl=https://deb.debian.org/debian suite=trixie
ARG GIT_LFS_VERSION=3.6.1-1+deb13u1
RUN apt-get update \
    && apt-get install -y --no-install-recommends "git-lfs=${GIT_LFS_VERSION}" \
    && rm -rf /var/lib/apt/lists/* \
    && git lfs install --system \
    && git lfs version

USER 10001
WORKDIR /workspace
