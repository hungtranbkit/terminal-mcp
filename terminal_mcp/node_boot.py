"""How a process on this host boots its view of the OTHER nodes.

Moved out of server_http.py so the read-only observer (observer_app.py)
can register the same config-declared remote nodes the full server does
without importing the full server's dependency graph -- see observer_app's
"Process surface" note. server_http re-exports every name here, so existing
callers and tests are unchanged.

Standard library plus three small project modules (controller, which the
observer already loads; node_credentials and connection_store, which only
touch sqlite); nothing here starts a loop or opens a listening socket.
"""
from __future__ import annotations

import logging
import os
import socket
import urllib.parse

from .controller import LOCAL_NODE_ID
from .node_credentials import token_fingerprint

_log = logging.getLogger(__name__)


def endpoint_is_this_host(endpoint: str) -> bool:
    """True if `endpoint`'s address belongs to the machine we are running on.

    Guards the one topology mistake docs/CONTROLLER_RUNBOOK.md calls out by
    name: the controller listing ITSELF in `nodes.remote`, so it registers
    itself as one of its own remote nodes. That is easy to reach by accident
    -- the repo ships a tracked `config.yaml`, and `default_config_path()`
    falls back to it whenever TERMINAL_MCP_CONFIG is unset, so a controller
    started by hand on a host that config still names as a worker registers
    a loop back to itself.

    Detection is a bind test rather than an interface enumeration: binding a
    UDP socket to an address succeeds only on a host that actually owns that
    address, it needs no third-party dependency (this project deliberately
    has none for host introspection -- see host_metrics.py) and it behaves
    the same on Linux, macOS and Windows. Port 0 is ephemeral, so this never
    collides with anything already listening.
    """
    host = urllib.parse.urlsplit(endpoint).hostname
    if not host:
        return False
    try:
        candidates = socket.getaddrinfo(host, None, type=socket.SOCK_DGRAM)
    except socket.gaierror:
        # Unresolvable is not "local" -- leave it to fail loudly as an
        # unreachable node rather than silently dropping it here.
        return False
    for family, socktype, proto, _canonname, sockaddr in candidates:
        try:
            probe = socket.socket(family, socktype, proto)
        except OSError:
            continue
        try:
            probe.bind(sockaddr)
            return True
        except OSError:
            continue
        finally:
            probe.close()
    return False


def resolve_boot_token(node_id: str, env_token: str | None, *, connection_store=None,
                       credentials=None) -> tuple[str | None, str]:
    """Which token a config-declared node boots with: (token, source).

    The env var is the default and stays the default. The saved 0600 token
    file replaces it only when the credential ledger says the file holds
    THIS node's ACTIVE token and the env value is not it -- the state a
    confirmed rotation leaves behind when the EnvironmentFile was never
    updated. This only chooses between tokens the controller already holds
    and its own ledger accepts; it never admits a new one. Unmanaged nodes
    (no ledger rows) keep the legacy env-only behaviour.
    """
    if connection_store is None or credentials is None:
        return env_token, "env"
    try:
        if not credentials.is_managed(node_id):
            return env_token, "env"
        active_id = credentials.active_token_id(node_id)
        if env_token and credentials.verify(node_id, env_token).token_id == active_id:
            return env_token, "env"
        saved = connection_store.get(node_id)
        file_token = connection_store.read_token(saved.token_file) if saved and saved.token_file else None
        if file_token and active_id and credentials.verify(node_id, file_token).token_id == active_id:
            return file_token, "token_file"
    except Exception:  # noqa: BLE001 -- precedence is advisory; never block startup on it
        _log.exception("nodes: could not check %r's token against the credential ledger", node_id)
    return env_token, "env"


def register_remote_nodes(controller, config, *, connection_store=None, credentials=None) -> list[str]:
    """Registers every `nodes.remote` entry on `controller`; returns the ids
    actually registered.

    Fails SOFT, never startup-fatal: a misconfigured or not-yet-deployed
    worker (token not exported, typo'd endpoint) must never take down the
    whole controller -- it just stays OFFLINE until onboarding finishes.

    The one entry it refuses outright is THIS host. A controller listed in
    its own `nodes.remote` registers itself as one of its own remote nodes,
    which docs/CONTROLLER_RUNBOOK.md calls out by name. That is refused here
    rather than left to config review, because the tracked `config.yaml`
    these entries can come from outlives any single host's topology -- it
    still described the previous controller as a worker after the fleet had
    moved on.
    """
    registered: list[str] = []
    for remote in config.nodes.remote_nodes:
        if remote.node_id == LOCAL_NODE_ID or endpoint_is_this_host(remote.endpoint):
            _log.error("nodes: refusing to register remote node %r (%s) -- that address is THIS host. "
                       "A controller listed in its own nodes.remote registers itself as one of its own "
                       "remote nodes; remove this entry from config.yaml.", remote.node_id, remote.endpoint)
            continue
        env_token = os.environ.get(remote.token_env)
        token, source = resolve_boot_token(remote.node_id, env_token, connection_store=connection_store,
                                           credentials=credentials)
        if source == "token_file":
            _log.warning("nodes: %r's %s (fingerprint %s) is not its ACTIVE credential; booting with the "
                         "rotated token file instead (fingerprint %s). Update the controller's "
                         "EnvironmentFile so the two agree.", remote.node_id, remote.token_env,
                         token_fingerprint(env_token) if env_token else "unset", token_fingerprint(token))
            # Inbound verification and later code read the env var; keep it
            # in step with what was registered.
            os.environ[remote.token_env] = token
        if not token:
            _log.warning("nodes: skipping remote node %r -- environment variable %s is not set "
                        "(this node will not be registered until it is)", remote.node_id, remote.token_env)
            continue
        controller.register_remote_node(remote.node_id, display_name=remote.display_name, hostname=remote.hostname,
                                        endpoint=remote.endpoint, token=token, max_sessions=remote.max_sessions,
                                        timeout=remote.timeout_seconds,
                                        self_heal_enabled=remote.self_heal_enabled,
                                        self_heal_action=remote.self_heal_action)
        _log.info("nodes: registered remote node %r (%s)", remote.node_id, remote.endpoint)
        registered.append(remote.node_id)
    return registered
