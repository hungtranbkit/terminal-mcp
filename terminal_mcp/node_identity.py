"""This host's own node identity, as the environment names it.

Kept in a module of its own, with no imports beyond the standard library,
so every entry point on a host -- the full HTTP server (server_http.py) and
the small read-only observer (observer_app.py) alike -- can resolve the
SAME identity without the observer having to import the full server's
dependency graph (see observer_app.py's "Process surface" note).

Both processes share one persistent NodeRegistry. If they disagree on the
local node id, each one registers its own row, the named controller
retires the placeholder `local` row (ControllerService.
retire_legacy_local_node), and the process that registered as `local` is
left holding a client for a node that no longer exists while the real row
has no client at all -- which reads as an empty session list with the
host reported `no_client`.
"""
from __future__ import annotations

import os

LOCAL_NODE_ID_ENV = "TERMINAL_MCP_LOCAL_NODE_ID"
LOCAL_NODE_NAME_ENV = "TERMINAL_MCP_LOCAL_NODE_NAME"


def local_node_identity() -> tuple[str, str]:
    """Optional host-local identity; preserve local/Local compatibility."""
    node_id = os.environ.get(LOCAL_NODE_ID_ENV, "local").strip() or "local"
    node_name = os.environ.get(LOCAL_NODE_NAME_ENV, "Local").strip() or "Local"
    return node_id, node_name
