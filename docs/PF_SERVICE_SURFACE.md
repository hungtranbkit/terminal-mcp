# PF service surface (`/pf/mcp`)

Closes the code half of `AUTHENTICATED_WRITE_SURFACE_ABSENT` (PF owner proposal, TMCP #172 comment 7435194952).
**Default OFF.** `/mcp` and its permissions are unchanged.

## What it is
- A second MCP server, `terminal_mcp/pf_service_surface.py`, on its **own listener**.
  - It binds loopback always, plus only the addresses listed in `TERMINAL_MCP_PF_SURFACE_BIND` (for example Dell's tailnet peer).
  - Its port is `TERMINAL_MCP_PF_SURFACE_PORT`, default 8768.
  - Its source allowlist is `TERMINAL_MCP_PF_SURFACE_ALLOWED_CIDRS`. The default is loopback only, and `/0` is refused.
  - No tunnel route is added.
- It has exactly three tools, `supervise`, `supervise_status` and `supervise_capabilities`.
  - They wrap the **same** `CompactTerminalTools._supervise_turn` that `/mcp` uses, so they share the same `DirectTaskSupervisor`, store and loop.
  - There is no send, send_keys, create_session or shell.
  - `supervise` accepts only `fence`, `mode`, `steps`, `max_continuations` and `continue_text`.
- It is stateless JSON over streamable HTTP. The SDK's DNS-rebinding guard accepts only this surface's own Host values.

## Identity
- **Bearer token:** the SDK `token_verifier` verifies it against `ServiceCredentialStore`.
  - The store is `node_credentials`' model in its **own file**, `TERMINAL_MCP_PF_SERVICE_CREDENTIALS_DB`, default `~/.local/state/terminal-mcp/pf-service-credentials.db`, mode 0600.
  - Tokens are stored as SHA-256 hashes, identified by a `token_id` fingerprint, and are ACTIVE, GRACE or REVOKED.
  - Node tokens and observer OAuth tokens can never verify here.
- **Principal binding:** the token's principal is resolved server-side. `TERMINAL_MCP_PF_SURFACE_PRINCIPALS=principal=pf.supervise+pf.status` grants its scopes, and an unbound principal gets 401.
- **Fence authority:** the principal becomes `AccessToken.client_id`, which gives `DispatchPrincipal.service`. That service must still be named in `TERMINAL_MCP_PF_FENCE_AUTHORITIES` (#172).
- **Scopes:** `supervise` needs `pf.supervise`; status and capabilities need `pf.status`. Status here is a pure read of the durable task state (`refresh=False`), so `pf.status` can never cause a pane write.
- **Audit:** every refusal (`VERIFY_REFUSED`, `PRINCIPAL_UNBOUND`, `SCOPE_DENIED`) and every mint, rotate and revoke goes to `service_auth_audit`, recorded by token_id only.

## Admin gates (each one is separate)
1. Merge this PR.
2. Mint the first credential: `python -m terminal_mcp.pf_service_token mint <principal> --out <0600 file>`. The secret is written only to that new file, never to stdout or argv. PF reads it from a 0600 file or systemd `LoadCredential=`.
3. Bind it: set `TERMINAL_MCP_PF_SURFACE_PRINCIPALS`, and set `TERMINAL_MCP_PF_FENCE_AUTHORITIES=projectflow-supervisor=<principal>`. Also turn on receiver fencing with `TERMINAL_MCP_PF_FENCE=1` (#172), and with `TERMINAL_MCP_PF_FENCE_V2=1` for timed fences (#173). The surface refuses every supervise that has no fence, so with fencing OFF every dispatch fails with `FENCE_UNSUPPORTED`, which is fail closed.
4. Enable it with `TERMINAL_MCP_PF_SURFACE=1`, plus `..._BIND` and `..._ALLOWED_CIDRS` for the PF host only, then restart. A restart of a production service is an admin action.
5. Rotate with `rotate --grace-seconds N`, confirm, then `revoke --token-id <old>`. Revocation takes effect immediately.

## Rollback
Unset `TERMINAL_MCP_PF_SURFACE`, or revert. Then revoke the principal's tokens.
