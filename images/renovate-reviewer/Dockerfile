# Reviewer image: public Python base plus a checksum-pinned Cursor CLI.
# Built by .gitea/workflows/renovate-reviewer.yaml into
# harbor.clt.milco.casa/homelab/renovate-reviewer.
# renovate: datasource=docker depName=python
ARG BASE_IMAGE=docker.io/library/python:3.12.16-trixie@sha256:9dd21fafb95870b99f9faa703a947d08feeb673048ad556e92ce503d0c086a95
FROM ${BASE_IMAGE}

# Cursor CLI version as published at https://cursor.com/install
# (https://downloads.cursor.com/lab/<version>/linux/x64/agent-cli-package.tar.gz).
# SHA-256 is the official sidecar (.../agent-cli-package.tar.gz.sha256).
# No Renovate datasource exists for this URL; bump both ARG values together.
ARG CURSOR_AGENT_VERSION=2026.11.22-e9042b2
ARG CURSOR_AGENT_SHA256=7663b1c5d1b56e095ef8e23bef38d66df6cfd665c4873470214e0e411f0f97b3

RUN apt-get update \
  && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    curl \
  && curl -fsSL -o /tmp/agent-cli-package.tar.gz \
    "https://downloads.cursor.com/lab/${CURSOR_AGENT_VERSION}/linux/x64/agent-cli-package.tar.gz" \
  && echo "${CURSOR_AGENT_SHA256}  /tmp/agent-cli-package.tar.gz" | sha256sum -c - \
  && mkdir -p /opt/cursor-agent \
  && tar --strip-components=1 -xzf /tmp/agent-cli-package.tar.gz -C /opt/cursor-agent \
  && ln -s /opt/cursor-agent/cursor-agent /usr/local/bin/agent \
  && ln -s /opt/cursor-agent/cursor-agent /usr/local/bin/cursor-agent \
  && rm -f /tmp/agent-cli-package.tar.gz \
  && apt-get purge -y curl \
  && apt-get autoremove -y --purge \
  && rm -rf /var/lib/apt/lists/* \
  && chmod -R a+rX /opt/cursor-agent

USER 65534:65534
