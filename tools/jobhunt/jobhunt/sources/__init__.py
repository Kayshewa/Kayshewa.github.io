"""Source adapters — one per ATS, behind a shared protocol (spec §5)."""

from __future__ import annotations

from ..models import ATS
from .base import SourceAdapter, SourceDegraded, SourceError
from .greenhouse import GreenhouseAdapter

#: Registry of implemented adapters. Phase 3 adds lever/ashby/smartrecruiters/workday.
ADAPTERS: dict[ATS, type[SourceAdapter]] = {
    ATS.GREENHOUSE: GreenhouseAdapter,
}


def adapter_for(ats: ATS) -> type[SourceAdapter] | None:
    return ADAPTERS.get(ats)


__all__ = [
    "ADAPTERS",
    "GreenhouseAdapter",
    "SourceAdapter",
    "SourceDegraded",
    "SourceError",
    "adapter_for",
]
