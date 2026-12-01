#!/usr/bin/env bash
# Isolated two-direction compatibility test: aa275 node agent on loopback,
# private HOME + private tmux socket; old (591b411) and new (aa275) clients.
set -Eeuo pipefail
W=$HOME/.cache/tmcp-128-work
T=$(mktemp -d "$W/pr148/compat/run.XXXXXX"); chmod 700 "$T"
mkdir -p "$T/home/work" "$T/tmux"
PY=/home/dell/workspace/terminal-mcp/.venv/bin/python
TOK=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'); printf '%s' "$TOK" > "$T/token"; chmod 600 "$T/token"
cp "$W/aa275-agent/config.example.yaml" "$T/config.yaml"
printf '\nsession_lifecycle:\n  enabled: true\n  allowed_cwd_roots: ["%s/home"]\n  protected_sessions: [terminal-mcp]\n  default_grant_mode: none\n' "$T" >> "$T/config.yaml"
PORT=18797
cleanup(){ kill "$AP" 2>/dev/null || true; wait "$AP" 2>/dev/null || true; env -u TMUX -u TMUX_PANE TMUX_TMPDIR="$T/tmux" tmux kill-server 2>/dev/null || true; }
trap cleanup EXIT
env -u TMUX -u TMUX_PANE HOME="$T/home" TMUX_TMPDIR="$T/tmux" PYTHONPATH="$W/aa275-agent" TERMINAL_MCP_CONFIG="$T/config.yaml" \
  "$PY" -B -m terminal_mcp.node_agent --node-id compat-test --controller-url http://127.0.0.1:9 --config "$T/config.yaml" \
  --host 127.0.0.1 --port $PORT --token-file "$T/token" --heartbeat-interval-seconds 3600 > "$T/agent.log" 2>&1 &
AP=$!
for i in $(seq 40); do curl -sf -m1 http://127.0.0.1:$PORT/v1/health >/dev/null && break; sleep 0.5; done
for mode in old new; do
  src=$W/aa275-agent; [ $mode = old ] && src=$W/old-591b411
  env -u TMUX -u TMUX_PANE HOME="$T/home" TMUX_TMPDIR="$T/tmux" PYTHONPATH="$src" "$PY" -B "$W/pr148/compat/client_checks.py" \
    http://127.0.0.1:$PORT "$TOK" "test-compat-$mode-$$" "$T/home/work" $mode
done
echo "agent_log_tail:"; tail -5 "$T/agent.log" | sed "s/$TOK/<tok>/g"
