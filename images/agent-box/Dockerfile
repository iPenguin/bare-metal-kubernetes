# Grok Build worker for the agent-box StatefulSet (docs/apps.md, Agent box).
# Tool versions and checksums are build args from .gitea/workflows/agent-box.yaml.
# Build context is the repo root (requirements-ci.lock, requirements.yml);
# Dockerfile.dockerignore keeps the rest out.
#
# renovate: datasource=docker depName=docker.io/library/python
ARG BASE_IMAGE=docker.io/library/python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM ${BASE_IMAGE}

ARG KUBECTL_VERSION
ARG HELM_VERSION
ARG HELM_SHA256
ARG KUBECONFORM_VERSION
ARG KUBECONFORM_SHA256
ARG CURSOR_AGENT_VERSION
ARG CURSOR_AGENT_SHA256

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# git/openssh-client: clone, push and SSH commit signing (ssh-keygen -Y sign)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git jq openssh-client ripgrep \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    test -n "$KUBECTL_VERSION" -a -n "$HELM_SHA256" -a -n "$KUBECONFORM_SHA256" -a -n "$CURSOR_AGENT_SHA256"; \
    cd /tmp; \
    curl -fsSLo kubectl "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/amd64/kubectl"; \
    echo "$(curl -fsSL "https://dl.k8s.io/release/v${KUBECTL_VERSION}/bin/linux/amd64/kubectl.sha256")  kubectl" | sha256sum -c; \
    install -m 0755 kubectl /usr/local/bin/kubectl; \
    curl -fsSLo helm.tgz "https://get.helm.sh/helm-v${HELM_VERSION}-linux-amd64.tar.gz"; \
    echo "${HELM_SHA256}  helm.tgz" | sha256sum -c; \
    tar -xzf helm.tgz linux-amd64/helm; \
    install -m 0755 linux-amd64/helm /usr/local/bin/helm; \
    curl -fsSLo kubeconform.tgz "https://github.com/yannh/kubeconform/releases/download/v${KUBECONFORM_VERSION}/kubeconform-linux-amd64.tar.gz"; \
    echo "${KUBECONFORM_SHA256}  kubeconform.tgz" | sha256sum -c; \
    tar -xzf kubeconform.tgz kubeconform; \
    install -m 0755 kubeconform /usr/local/bin/kubeconform; \
    curl -fsSLo agent.tgz "https://downloads.cursor.com/lab/${CURSOR_AGENT_VERSION}/linux/x64/agent-cli-package.tar.gz"; \
    echo "${CURSOR_AGENT_SHA256}  agent.tgz" | sha256sum -c; \
    mkdir -p /opt/cursor-agent; \
    tar --strip-components=1 -xzf agent.tgz -C /opt/cursor-agent; \
    ln -s /opt/cursor-agent/cursor-agent /usr/local/bin/cursor-agent; \
    ln -s /opt/cursor-agent/cursor-agent /usr/local/bin/agent; \
    rm -rf /tmp/*

# Repo lint tools, same hashed lock as pr-checks; collections baked in so
# ansible-lint runs offline.
COPY requirements-ci.lock requirements.yml /tmp/
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements-ci.lock \
    && ansible-galaxy collection install -r /tmp/requirements.yml -p /usr/share/ansible/collections \
    && rm /tmp/requirements-ci.lock /tmp/requirements.yml

RUN useradd --uid 10001 --user-group --no-create-home --home-dir /workspace/agent-home --shell /bin/bash agent
USER 10001
WORKDIR /workspace
ENTRYPOINT ["cursor-agent"]
