# ProjectFlow supervised receipt rollout

Keep the controller on its installed known-good revision during receiver rollout.
The new Unix receiver preserves the existing authorized `/send` route and adds
`/send-pinned`. A pinned request to an older receiver reports
`PINNED_SEND_UNSUPPORTED` before input. There is no unpinned fallback. The new
controller parks an unpinned managed dispatch, including continuation of an
already dispatched legacy task, when it reaches its next write boundary.

## Receiver-first release gate

1. The fleet release owner records the actual unit, package or checkout SHA,
   health, and pane IDs and PIDs on the target worker. The Mac worker was
   observed at `5d4ee0a29f2b98d6d35230bbe8d4881b402d328c`. Verify the current
   HP, Dell, M910 and NEC1 versions from the installed units before changing
   anything. Windows has no supported tmux pin capability.
2. Use the existing isolated release checkout and unit procedures in
   [multi-node.md](multi-node.md) and [the systemd guide](../deploy/systemd/README.md).
   Reuse the current credentials, grants and service configuration. Keep the
   prior worker artifact. Restart only the node-agent service, never tmux.
   Compare pane IDs and PIDs and verify authenticated node health.
3. In an authorized disposable session, verify a correct pin, wrong pin,
   same-pane respawn, lost acknowledgement and same-key replay. Confirm the
   live controller can still use the existing authorized route.
4. The controller release owner checks only active supervised receipts for
   rows already dispatched with no session-instance binding. Drain the task
   normally or record an explicit handoff with its current owner. Do not
   cancel, redispatch, backfill from a name or label, or cut over while an
   unreviewed legacy continuation is still needed.
5. Cut over HP controller and sidecar only after the target receivers and
   legacy drain gates pass. Keep existing data and metadata; verify the
   deployed SHAs, scoped auth, active task identity, and one authorized end-to-end
   canary. Stop if any actual input receipt is uncertain.

## Read-only receipt scope

The controller verifies its existing Cloudflare Access JWT and requires
`TERMINAL_MCP_PROJECTFLOW_RECEIPT_SUBJECT` to match the verified subject.
`TERMINAL_MCP_PROJECTFLOW_RECEIPT_IDS` is a comma-separated list of exact
approved supervised task IDs. Empty scope permits no task detail. The single
GET endpoint returns either an authorized receipt by task ID or confidence
only by session instance. It does not enumerate the task database. Use a
dedicated, already authorized Access service subject. Do not reuse an
interactive user token or expose the credentials in logs.

## Rollback

Disable the ProjectFlow receipt reader and public aliases first if needed.
Restore the prior verified controller/sidecar artifact before rolling back
receivers. Preserve durable receipts and existing grants. The fleet release
owner verifies service health and that the pane list and PIDs are unchanged.
