"""Source adapters — one per ATS, behind a shared protocol (spec §5)."""

from __future__ import annotations

from ..models import ATS
from .ashby import AshbyAdapter
from .base import SourceAdapter, SourceDegraded, SourceError
from .greenhouse import GreenhouseAdapter
from .lever import LeverAdapter
from .smartrecruiters import SmartRecruitersAdapter
from .workable import WorkableAdapter
from .workday import WorkdayAdapter

#: Every implemented adapter, keyed by the ATS value used in companies.yaml.
ADAPTERS: dict[ATS, type[SourceAdapter]] = {
    ATS.GREENHOUSE: GreenhouseAdapter,
    ATS.LEVER: LeverAdapter,
    ATS.ASHBY: AshbyAdapter,
    ATS.SMARTRECRUITERS: SmartRecruitersAdapter,
    ATS.WORKABLE: WorkableAdapter,
    ATS.WORKDAY: WorkdayAdapter,
}

#: ATSes whose public API names the employer, so `sources check` can verify a token
#: automatically. Everything else needs a human to eyeball the board once.
SELF_IDENTIFYING: frozenset[ATS] = frozenset(
    {ATS.GREENHOUSE, ATS.WORKABLE, ATS.SMARTRECRUITERS}
)


def adapter_for(ats: ATS) -> type[SourceAdapter] | None:
    return ADAPTERS.get(ats)


__all__ = [
    "ADAPTERS",
    "SELF_IDENTIFYING",
    "AshbyAdapter",
    "GreenhouseAdapter",
    "LeverAdapter",
    "SmartRecruitersAdapter",
    "SourceAdapter",
    "SourceDegraded",
    "SourceError",
    "WorkableAdapter",
    "WorkdayAdapter",
    "adapter_for",
]
