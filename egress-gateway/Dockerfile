# The egress gateway: see gateway.js. No dependencies beyond Node itself.
FROM node:24-slim

COPY gateway.js /opt/gateway.js

USER node
ENTRYPOINT ["node", "/opt/gateway.js"]
