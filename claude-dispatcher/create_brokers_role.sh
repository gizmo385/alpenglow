#!/bin/bash
# Create the claude_brokers database role: it may log in to claude_dispatcher,
# read the id, status and profile of runs, and keep the proving tables and the
# broker actions that wait for a person, and nothing else. The brokers use it
# to check that a token's run is still
# running (README "Brokers"), and to keep proving stacks' files and history.
# The dispatcher grants the proving tables again on every start, so an
# existing role needs no rerun.
#
# Run once, after the dispatcher has started (it creates the runs table), and
# put the printed password in .brokers_env as PGPASSWORD.
#
# Usage: ./create_brokers_role.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/../postgres/.env"

CONTAINER_NAME=$(sudo docker ps --filter "name=postgres-postgres" --format '{{.Names}}' | head -n 1)
if [[ -z "$CONTAINER_NAME" ]]; then
    echo "Error: No running postgres container found matching 'postgres-postgres'."
    exit 1
fi

PASSWORD=$(openssl rand -hex 32)

sudo docker exec -i "$CONTAINER_NAME" psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d claude_dispatcher <<SQL
DO \$\$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'claude_brokers') THEN
        CREATE ROLE claude_brokers WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT CONNECTION LIMIT 5;
    END IF;
END
\$\$;
ALTER ROLE claude_brokers WITH PASSWORD '${PASSWORD}';
REVOKE ALL ON DATABASE claude_dispatcher FROM claude_brokers;
GRANT CONNECT ON DATABASE claude_dispatcher TO claude_brokers;
GRANT USAGE ON SCHEMA public TO claude_brokers;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM claude_brokers;
GRANT SELECT (id, status, profile) ON runs TO claude_brokers;
GRANT SELECT, INSERT, UPDATE, DELETE ON proving_snapshots, proving_events, proving_expiry, proving_links, proving_limits
  TO claude_brokers;
GRANT USAGE ON SEQUENCE proving_snapshots_id_seq, proving_events_id_seq, proving_links_id_seq TO claude_brokers;
GRANT SELECT, INSERT, UPDATE ON broker_actions TO claude_brokers;
GRANT USAGE ON SEQUENCE broker_actions_id_seq TO claude_brokers;
SQL

echo ""
echo "Put this in .brokers_env:"
echo "PGPASSWORD=${PASSWORD}"
