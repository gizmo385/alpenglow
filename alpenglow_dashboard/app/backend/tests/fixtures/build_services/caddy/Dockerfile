FROM caddy:2.11.9-builder AS builder
RUN xcaddy build
FROM caddy:2.11.9
COPY --from=builder /usr/bin/caddy /usr/bin/caddy
