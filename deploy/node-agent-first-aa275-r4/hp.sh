#!/usr/bin/env bash
# Run hp_side.py on the HP controller host in memory (nothing written there).
# Usage: ./hp.sh gate <node> | verify <node> <since_epoch> <sessions_json> | canary <node> <name>
set -Eeuo pipefail
here="$(cd "$(dirname "$0")" && pwd -P)"
args=$(printf '%q ' "$@")
exec timeout 240 ssh -o BatchMode=yes hp-net "set -e; eval \"\$(systemctl --user show terminal-mcp-http -p Environment --value | tr ' ' '\n' | grep -E '^(TERMINAL_MCP_CONFIG|TERMINAL_MCP_TRUSTED_VPN_CIDRS)=' | sed 's/^/export /')\"; cd / && /home/kimex/workspace/terminal-mcp/.venv/bin/python -I -B - $args" < "$here/hp_side.py"
