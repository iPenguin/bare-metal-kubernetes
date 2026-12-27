# Grok Build worker for the agent-box StatefulSet (docs/apps.md, Agent box).
# Tool versions and checksums are build args from .gitea/workflows/agent-box.yaml.
# Bot-tool pins come from hosts/group_vars/all/versions.yaml (docs/bot-tools.md).
# Build context is the repo root; Dockerfile.dockerignore keeps the rest out.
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
    && apt-get install -y --no-install-recommends ca-certificates curl git jq openssh-client ripgrep shellcheck \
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
# ansible-lint runs offline. The installer falls back to GitHub if Galaxy is down.
COPY requirements-ci.lock requirements.yml scripts/install-ansible-collections.sh /tmp/
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements-ci.lock \
    && /tmp/install-ansible-collections.sh -r /tmp/requirements.yml -p /usr/share/ansible/collections \
    && rm /tmp/requirements-ci.lock /tmp/requirements.yml /tmp/install-ansible-collections.sh

# Homelab bot tools (docs/bot-tools.md). /workspace is a PVC, so install to
# /usr/local/bin and /opt/bot-tools, not $HOME. Skip scrape/RSS/PDF packages.
COPY hosts/group_vars/all/versions.yaml /tmp/versions.yaml
COPY roles/bot_tools/files/extract.py /tmp/extract.py
COPY images/agent-box/bot-tools.lock /tmp/bot-tools.lock
RUN set -eux; \
    pin() { local v; v=$(sed -n "s/^${1}: *//p" /tmp/versions.yaml); v=${v%%#*}; v=${v%\"}; v=${v#\"}; echo "${v%% *}"; }; \
    YQ_VERSION=$(pin bot_tools_yq_version); \
    YQ_SHA256=$(pin bot_tools_yq_sha256); \
    TEA_VERSION=$(pin bot_tools_tea_version); \
    TEA_SHA256=$(pin bot_tools_tea_sha256); \
    FD_VERSION=$(pin bot_tools_fd_version); \
    FD_SHA256=$(pin bot_tools_fd_sha256); \
    DUCKDB_VERSION=$(pin bot_tools_duckdb_version); \
    DUCKDB_SHA256=$(pin bot_tools_duckdb_sha256); \
    SQLITE_VERSION=$(pin bot_tools_sqlite_version); \
    SQLITE_YEAR=$(pin bot_tools_sqlite_year); \
    SQLITE_SHA256=$(pin bot_tools_sqlite_sha256); \
    test -n "$YQ_SHA256" -a -n "$TEA_SHA256" -a -n "$FD_SHA256" -a -n "$DUCKDB_SHA256" -a -n "$SQLITE_SHA256"; \
    grep -q "^duckdb==${DUCKDB_VERSION} " /tmp/bot-tools.lock; \
    SQLITE_FILEVER=$(printf '%s%02d%02d00' "${SQLITE_VERSION%%.*}" "$(echo "$SQLITE_VERSION" | cut -d. -f2)" "$(echo "$SQLITE_VERSION" | cut -d. -f3)"); \
    cd /tmp; \
    curl -fsSLo yq "https://github.com/mikefarah/yq/releases/download/v${YQ_VERSION}/yq_linux_amd64"; \
    echo "${YQ_SHA256}  yq" | sha256sum -c; \
    install -m 0755 yq /usr/local/bin/yq; \
    curl -fsSLo tea "https://dl.gitea.com/tea/${TEA_VERSION}/tea-${TEA_VERSION}-linux-amd64"; \
    echo "${TEA_SHA256}  tea" | sha256sum -c; \
    install -m 0755 tea /usr/local/bin/tea; \
    curl -fsSLo fd.tgz "https://github.com/sharkdp/fd/releases/download/v${FD_VERSION}/fd-v${FD_VERSION}-x86_64-unknown-linux-gnu.tar.gz"; \
    echo "${FD_SHA256}  fd.tgz" | sha256sum -c; \
    python3 extract.py fd.tgz "fd-v${FD_VERSION}-x86_64-unknown-linux-gnu/fd" /tmp/fd; \
    install -m 0755 fd /usr/local/bin/fd; \
    curl -fsSLo duckdb.tgz "https://github.com/duckdb/duckdb/releases/download/v${DUCKDB_VERSION}/duckdb-cli-linux-amd64.tar.gz"; \
    echo "${DUCKDB_SHA256}  duckdb.tgz" | sha256sum -c; \
    python3 extract.py duckdb.tgz duckdb /tmp/duckdb; \
    install -m 0755 duckdb /usr/local/bin/duckdb; \
    curl -fsSLo sqlite.zip "https://sqlite.org/${SQLITE_YEAR}/sqlite-tools-linux-x64-${SQLITE_FILEVER}.zip"; \
    echo "${SQLITE_SHA256}  sqlite.zip" | sha256sum -c; \
    python3 extract.py sqlite.zip sqlite3 /tmp/sqlite3; \
    install -m 0755 sqlite3 /usr/local/bin/sqlite3; \
    python3 -m venv /opt/bot-tools/venv; \
    /opt/bot-tools/venv/bin/pip install --disable-pip-version-check --no-cache-dir \
        --require-hashes --no-deps --only-binary=:all: -r /tmp/bot-tools.lock; \
    printf '%s\n' '#!/bin/sh' 'exec /opt/bot-tools/venv/bin/python "$@"' > /usr/local/bin/bot-python; \
    chmod 0755 /usr/local/bin/bot-python; \
    ln -sfn /opt/bot-tools/venv/bin/httpx /usr/local/bin/httpx; \
    ln -sfn /opt/bot-tools/venv/bin/jsonschema /usr/local/bin/jsonschema; \
    yq --version; tea --version; fd --version; duckdb --version; sqlite3 --version; \
    bot-python -c 'import duckdb, httpx, jsonschema, pydantic, tenacity'; \
    httpx --help >/dev/null; jsonschema --help >/dev/null; \
    rm -rf /tmp/*

RUN useradd --uid 10001 --user-group --no-create-home --home-dir /workspace/agent-home --shell /bin/bash agent
USER 10001
WORKDIR /workspace
ENTRYPOINT ["cursor-agent"]
