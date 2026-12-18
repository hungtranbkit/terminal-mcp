"""Advisory-only duplicate-create checks for MCP session creation.

Rescoped from PR #111 (session lifecycle hygiene). The original design
returned a ``SESSION_CREATE_ADVISORY`` error and refused to create until
the caller retried with ``confirm_advisories=true``; this slice keeps
only the advice. Creation always proceeds exactly as it did before --
advisories are attached to a successful receipt so the caller can reuse
an existing session next time or clean up sprawl, but they never block,
attach to, rename, or delete a session, and there is no confirmation
parameter to widen the create API with.

Checks are scoped to an explicit working directory: without one there
is no project to compare against, so no fleet listing is spent at all.
With one, listing is a single bounded fleet read. A session's cwd is
only present in that listing when the caller may already read the
session (see ``TerminalService.terminal_list_sessions``), so unreadable
sessions never contribute names or paths to an advisory. An incomplete
or unreadable inventory is reported as an advisory and creation still
proceeds: duplicate detection is best-effort advice, not a gate, so it
must not become a new failure mode for creating sessions while a node
is offline.

Creates are serialized in-process around check + create + label commit
so two concurrent same-task creates cannot both miss each other: the
second one observes the first one's committed label and gets the
same-task advisory. Serialization is process-local only.
"""
from __future__ import annotations

import os
import threading
from typing import Any, Callable

from .task_labels import summarize_prompt

_CREATE_LOCK = threading.Lock()

#: Existing sessions in one working directory at/above which creating
#: another one earns a project-sprawl advisory (i.e. the fourth session).
PROJECT_SPRAWL_THRESHOLD = 3


def _duplicate_advisories(controller: Any, *, cwd: str,
                          initial_prompt: str | None,
                          label_index: Callable[[], dict] | None) -> list[dict[str, Any]]:
    """Best-effort duplicate/sprawl advice for one explicit cwd.

    Never raises: any inventory failure degrades to a single
    SESSION_AUDIT_UNAVAILABLE advisory instead of breaking creation.
    """
    advisories: list[dict[str, Any]] = []
    try:
        listing = controller.terminal_list_sessions(budget_seconds=3.0) or {}
        if listing.get("error"):
            advisories.append({"code": "SESSION_AUDIT_UNAVAILABLE",
                               "reason": str(listing.get("error")),
                               "recommendation": "duplicate check unavailable; "
                                                 "reuse an existing session if one fits"})
            return advisories
        gaps = listing.get("unreachable_nodes") or listing.get("source_errors")
        if gaps:
            advisories.append({"code": "SESSION_AUDIT_PARTIAL", "unverified": gaps,
                               "recommendation": "inventory is partial, so a duplicate "
                                                 "session may exist on an unverified node"})
        sessions = listing.get("sessions", [])
        project = os.path.realpath(cwd)
        same_project = [row for row in sessions
                        if row.get("name") and row.get("cwd")
                        and os.path.realpath(row["cwd"]) == project]
        wanted = summarize_prompt(initial_prompt) if initial_prompt else None
        if wanted and label_index is not None:
            labels = label_index()
            matches = []
            for (node_id, session), label in labels.items():
                if str(label.get("summary") or "").casefold() != wanted.casefold():
                    continue
                # The labelled session must still be live in this project.
                # When the listing carries a node_id it must be the label's
                # node, so a same-named session on another node cannot
                # produce a false same-task advisory.
                if any(row.get("name") == session
                       and (row.get("node_id") is None
                            or str(row.get("node_id")) == str(node_id))
                       for row in same_project):
                    matches.append(session)
            if matches:
                advisories.append({"code": "SAME_TASK_SESSION_EXISTS",
                                   "sessions": sorted(set(matches)),
                                   "recommendation": "reuse a listed session or "
                                                     "explicitly choose parallel work"})
        if len(same_project) >= PROJECT_SPRAWL_THRESHOLD:
            advisories.append({"code": "PROJECT_SESSION_SPRAWL", "project": project,
                               "existing_sessions": sorted(row["name"] for row in same_project),
                               "recommendation": "reuse an existing project session when possible"})
    except Exception as exc:  # noqa: BLE001 -- advice must never break creation
        advisories = [{"code": "SESSION_AUDIT_UNAVAILABLE",
                       "reason": type(exc).__name__,
                       "recommendation": "duplicate check unavailable; "
                                         "reuse an existing session if one fits"}]
    return advisories


def create_session_with_advisories(controller: Any, *, name: str, agent_type: str,
                                   cwd: str | None, initial_prompt: str | None = None,
                                   label_index: Callable[[], dict] | None = None,
                                   on_created: Callable[[dict[str, Any]], None] | None = None,
                                   **create_kwargs: Any) -> dict[str, Any]:
    """Create a session, attaching duplicate-create advisories if any.

    Advisory-only: the create call is always made with the caller's exact
    arguments, and its result (success or error) is returned unchanged
    apart from an added ``advisories`` list on success. ``on_created``
    (the task-label commit) runs inside the create lock so a concurrent
    same-task create observes it; a label failure never masks a session
    that was actually created.
    """
    advisories: list[dict[str, Any]] = []
    with _CREATE_LOCK:
        if cwd:
            advisories = _duplicate_advisories(
                controller, cwd=cwd, initial_prompt=initial_prompt,
                label_index=label_index)
        result = controller.terminal_create_session(name, agent_type, cwd,
                                                    initial_prompt=initial_prompt,
                                                    **create_kwargs)
        if isinstance(result, dict) and "error" not in result and on_created is not None:
            try:
                on_created(result)
            except Exception:  # noqa: BLE001 -- a label never breaks the real action
                pass
    if advisories and isinstance(result, dict) and "error" not in result:
        result["advisories"] = advisories
    return result
