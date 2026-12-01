#!/usr/bin/env bash
# One node at a time, from Dell. Usage: ./upgrade_node.sh <dell-linux|m910> [--stage-only]
# Order: HP read-only gate -> (copy kit) -> node verify/stage/preflight -> HP gate again ->
# node activate (own drop-in, agent-only restart, auto-rollback inside) -> HP verify
# (heartbeat, health, /v1/resolve-cwd, aa275 target-volume predicate, sessions kept)
# -> live create/kill/reopen/delete canary via the controller. HP verify failure => node rollback.
set -Eeuo pipefail
umask 077
here="$(cd "$(dirname "$0")" && pwd -P)"
node="$1"; mode="${2:-}"
kit_name="$(basename "$here")"
out="$here/receipts/$node"; mkdir -p "$out"
ts() { date -u +%Y%m%dT%H%M%SZ; }
case "$node" in
  dell-linux) R() { (cd "$here" && "$@"); }; ;;
  m910) host=thinkcentre
        R() { ssh -o BatchMode=yes "$host" "cd ~/.local/state/terminal-mcp/$kit_name && $(printf '%q ' "$@")"; }
        ssh -o BatchMode=yes "$host" "mkdir -p -m 700 ~/.local/state/terminal-mcp/$kit_name/nodes"
        ( cd "$here" && tar cf - $(cut -d' ' -f3- IMMUTABLE_SHA256SUMS) IMMUTABLE_SHA256SUMS ) |
          ssh -o BatchMode=yes "$host" "cd ~/.local/state/terminal-mcp/$kit_name && tar xf - && sha256sum -c --quiet IMMUTABLE_SHA256SUMS && echo KIT_COPY_VERIFIED" ;;
  *) echo "unsupported node: $node (owner-run nodes use node_upgrade.py directly)"; exit 2;;
esac
"$here/hp.sh" gate "$node" | tee "$out/gate-pre-$(ts).json"
R python3 -B node_upgrade.py --verify-packet "nodes/$node.json"
R python3 -B node_upgrade.py --stage "nodes/$node.json" | tee "$out/stage-$(ts).txt"
R python3 -B node_upgrade.py --preflight "nodes/$node.json" | tee "$out/preflight-$(ts).txt"
[ "$mode" = --stage-only ] && { echo "STAGE_ONLY_DONE $node"; exit 0; }
# Baseline canary on the OLD agent: proves the controller route before any change.
# --capacity-full: the node's own max_sessions is reached. Then BOTH canaries must be refused
# with exactly NODE_AT_SESSION_CAPACITY (raised by the agent itself, so the create route is still
# exercised end to end); no owner session is ever deleted to make room.
expect='"verdict": "PASS"'
[ "$mode" = --capacity-full ] && expect='CREATE_FAILED:NODE_AT_SESSION_CAPACITY'
canary() { { "$here/hp.sh" canary "$node" "tmcp-agentcanary-$node-$1-$(date -u +%H%M%S)" 2>&1 || true; } | tee "$out/canary-$1-$(ts).json" | grep -F "$expect" >/dev/null; }
canary pre
gate=$("$here/hp.sh" gate "$node"); echo "$gate" | tee "$out/gate-final-$(ts).json"
sessions=$(printf '%s' "$gate" | python3 -c 'import json,sys;d=json.load(sys.stdin);assert d["verdict"]=="PASS";print(json.dumps(d["sessions"]))')
since=$(date +%s)
R python3 -B node_upgrade.py --activate "nodes/$node.json" | tee "$out/activate-$(ts).txt"
if ! "$here/hp.sh" verify "$node" "$since" "$sessions" | tee "$out/verify-$(ts).json" | grep '"verdict": "PASS"' >/dev/null; then
  echo "HP_VERIFY_FAILED -> rollback $node"
  R python3 -B node_upgrade.py --rollback "nodes/$node.json" | tee "$out/rollback-$(ts).txt"
  exit 1
fi
if ! canary post; then
  echo "POST_CANARY_FAILED -> rollback $node"
  R python3 -B node_upgrade.py --rollback "nodes/$node.json" | tee "$out/rollback-$(ts).txt"
  exit 1
fi
echo "NODE_UPGRADE_PASS $node"
