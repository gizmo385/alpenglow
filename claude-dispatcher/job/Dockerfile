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
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# The node user (uid 1000). Jobs run with a read-only root filesystem and
# tmpfs for $HOME and /work.
USER node
WORKDIR /work
ENV CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    DISABLE_AUTOUPDATER=1
ENTRYPOINT ["claude"]
