# The egress proxy that sits in front of every Claude job: its only way out.
# Its own image, separate from the job image, so updating Claude Code in the
# job image never touches the proxy and the job image can't change it.
# Built on the *job* daemon (rootless), not the main one: see ../README.md.
FROM node:24-slim

COPY egress-proxy.js /opt/egress-proxy.js

USER node
ENTRYPOINT ["node", "/opt/egress-proxy.js"]
