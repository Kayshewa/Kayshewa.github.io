"""The shared adapter contract.

One source failing never aborts a run (spec §12): adapters raise, the run loop catches,
and the failure lands in the digest's source-health section instead of a traceback.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from ..http import HttpClient
from ..models import Company, RawPosting


class SourceError(RuntimeError):
    """The source could not be read at all — treat the company as unchecked this run."""


class SourceDegraded(SourceError):
    """The source answered, but not usably (404 board, schema drift, partial page)."""


@runtime_checkable
class SourceAdapter(Protocol):
    """Fetch every open posting for one company from its ATS."""

    name: str

    def __init__(self, http: HttpClient) -> None: ...

    def fetch(self, company: Company) -> list[RawPosting]: ...

    def board_identity(self, company: Company) -> str | None:
        """Return the employer name the ATS itself reports for this token.

        Used by ``jobhunt sources check`` to catch a token that points at somebody
        else's board. ``None`` means the ATS exposes no such metadata.
        """
        ...
