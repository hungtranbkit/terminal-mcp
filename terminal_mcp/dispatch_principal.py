"""Server-side attribution for durable terminal dispatch."""
from dataclasses import dataclass


@dataclass(frozen=True)
class DispatchPrincipal:
    channel: str
    service: str | None = None
    requester: str | None = None

    @classmethod
    def from_authenticated_mcp(cls, token, *, human_subject=None):
        """Use only SDK-validated auth context and a trusted human resolver.

        A client ID identifies the OAuth client. A token subject may identify
        a service account, so the caller must positively resolve a human.
        """
        if token is None:
            return cls("mcp")
        client_id = getattr(token, "client_id", None)
        subject = human_subject(token) if human_subject else None
        return cls("mcp", client_id or None, subject or None)
