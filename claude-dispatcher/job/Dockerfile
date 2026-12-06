# The image every Claude job runs in. The egress proxy in front of it has its
# own image (../egress/).
# The dispatcher builds it on the *job* daemon (rootless), tagged by a hash of
# this folder, so a change here is picked up by the next run: see ../README.md.
FROM node:24-slim

# Pinned; bump deliberately. The next run builds the new version.
ARG CLAUDE_CODE_VERSION=2.1.309
RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force

# git: session agents' repo copy is a git repo, so their change so far comes
# back as a diff, and Claude can use git on it.
RUN apt-get update && apt-get install -y --no-install-recommends git python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*

# The repo's pin tool (tools/pin), so agents can run ./pin on their copy
# without downloading anything: Python and pin's one dependency live here, and
# ./pin runs pin's code from the copy itself (PIN_PYTHON). Keep the version in
# step with tools/pin/uv.lock.
ARG RUAMEL_YAML_VERSION=0.19.1
RUN python3 -m venv /opt/pin \
    && /opt/pin/bin/pip install --no-cache-dir "ruamel.yaml==${RUAMEL_YAML_VERSION}"
# `pin` on PATH, for any repo copy, old or new (see the script).
COPY pin /usr/local/bin/pin

# The node user (uid 1000). Jobs run with a read-only root filesystem and
# tmpfs for $HOME and /work.
USER node
WORKDIR /work
ENV CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    DISABLE_AUTOUPDATER=1 \
    PIN_PYTHON=/opt/pin/bin/python \
    PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["claude"]
