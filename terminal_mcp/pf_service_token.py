"""Admin CLI for PF service-surface credentials (no production token is created
by code or tests: running this against the production store is an admin action).

    python -m terminal_mcp.pf_service_token mint   PRINCIPAL --out FILE [--db DB]
    python -m terminal_mcp.pf_service_token rotate PRINCIPAL --out FILE [--grace-seconds N] [--db DB]
    python -m terminal_mcp.pf_service_token revoke PRINCIPAL [--token-id ID] [--db DB]
    python -m terminal_mcp.pf_service_token list   PRINCIPAL [--db DB]

The plaintext is written ONCE to a new 0600 file (O_EXCL: never overwritten),
never to stdout, argv or logs; the store keeps only its sha256. Output names
tokens by token_id only. Binding the principal to scopes
(TERMINAL_MCP_PF_SURFACE_PRINCIPALS) and to the fence authority
(TERMINAL_MCP_PF_FENCE_AUTHORITIES) are separate admin steps.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path

from .node_credentials import ACTIVE
from .pf_service_surface import ServiceCredentialStore

DEFAULT_ROTATION_GRACE_SECONDS = 86400


def _write_secret(path: Path, token: str) -> None:
    """Create `path` (never an existing file) and write the secret; on any
    failure after creating it, remove what this call created."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(token)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="terminal_mcp.pf_service_token")
    parser.add_argument("command", choices=("mint", "rotate", "revoke", "list"))
    parser.add_argument("principal")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--token-id")
    parser.add_argument("--grace-seconds", type=int, default=DEFAULT_ROTATION_GRACE_SECONDS)
    ns = parser.parse_args(argv)
    store = ServiceCredentialStore(ns.db)
    principal = store._validate(ns.principal)
    if ns.command in ("mint", "rotate"):
        if ns.out is None:
            parser.error("--out FILE is required (the secret is never printed)")
        if ns.out.exists():
            parser.error(f"{ns.out} exists; refusing to overwrite a secret file")
        current = [c for c in store.list_for(principal) if c.status == ACTIVE]
        if ns.command == "mint" and current:
            parser.error(f"{principal} already has an ACTIVE token; use rotate")
        if ns.command == "rotate" and not current:
            parser.error(f"{principal} has no ACTIVE token; use mint")
        if ns.grace_seconds < 0:
            parser.error("--grace-seconds must be >= 0")
        # Persist the secret FIRST: if the file cannot be written, nothing is
        # rotated and the current credential stays ACTIVE (Codex review of #174).
        plaintext = secrets.token_hex(32)
        try:
            _write_secret(ns.out, plaintext)
        except OSError:
            store.audit("ROTATION_ABORTED", principal=principal, detail="secret_file_write_failed")
            print(json.dumps({"error": "SECRET_FILE_WRITE_FAILED", "principal": principal}))
            return 1
        try:
            record, _ = store.rotate(principal, grace_seconds=ns.grace_seconds if current else 0,
                                     new_token=plaintext)
        except Exception:
            ns.out.unlink(missing_ok=True)  # no credential was created for it
            store.audit("ROTATION_ABORTED", principal=principal, detail="store_rotation_failed")
            raise
        store.audit("ROTATED" if current else "MINTED", principal=principal, token_id=record.token_id,
                    detail=f"grace_seconds={ns.grace_seconds}" if current else "")
        print(json.dumps({"principal": principal, "token_id": record.token_id, "secret_file": str(ns.out)}))
        return 0
    if ns.command == "revoke":
        rows = store.revoke(principal, token_id=ns.token_id, reason="admin_revoke")
        store.audit("REVOKED", principal=principal, token_id=ns.token_id or "*")
        print(json.dumps([r.to_dict() for r in rows]))
        return 0
    print(json.dumps([r.to_dict() for r in store.list_for(principal)]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
