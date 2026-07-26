"""Ashby adapter.

    GET https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true

Quirks handled here:

* ``isListed: false`` means the posting is not public. Those are dropped — surfacing a
  role that isn't actually open is exactly the kind of false positive this tool exists
  to avoid.
* Compensation arrives as a *rendered string* ("$180K – $240K"), not numbers. It is
  passed through as text for the shared parser rather than re-implemented here, and
  ``shouldDisplayCompensationOnJobBoard: false`` means the employer chose not to
  publish, so nothing is read from it at all.
* ``isRemote`` is a separate boolean from ``location``; a remote job usually still
  names a city.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from dateutil import parser as date_parser
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..comp import parse_comp
from ..http import FetchError, HttpClient
from ..logging import get_logger
from ..models import Company, CompRange, RawPosting
from .base import SourceDegraded, SourceError

log = get_logger("source.ashby")

BASE_URL = "https://api.ashbyhq.com/posting-api/job-board"


class _SecondaryLocation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    location: str | None = None


class _Compensation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    compensationTierSummary: str | None = None
    scrapeableCompensationSalarySummary: str | None = None


class AshbyJob(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    title: str
    jobUrl: str
    applyUrl: str | None = None
    location: str | None = None
    secondaryLocations: list[_SecondaryLocation] = Field(default_factory=list)
    department: str | None = None
    team: str | None = None
    isListed: bool = True
    isRemote: bool = False
    descriptionHtml: str | None = None
    descriptionPlain: str | None = None
    publishedAt: str | None = None
    updatedAt: str | None = None
    employmentType: str | None = None
    compensation: _Compensation | None = None
    shouldDisplayCompensationOnJobBoard: bool = False


class AshbyBoard(BaseModel):
    model_config = ConfigDict(extra="ignore")

    apiVersion: str | None = None
    jobs: list[AshbyJob] = Field(default_factory=list)


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = date_parser.parse(value)
    except (ValueError, OverflowError, TypeError) as exc:
        log.debug("unparseable ashby timestamp", extra={"value": value, "error": str(exc)})
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _location(job: AshbyJob) -> str | None:
    parts: list[str] = []
    if job.isRemote:
        parts.append("Remote")
    if job.location:
        parts.append(job.location)
    elif job.secondaryLocations:
        first = next((s.location for s in job.secondaryLocations if s.location), None)
        if first:
            parts.append(first)
    return " - ".join(dict.fromkeys(parts)) or None


def _comp(job: AshbyJob) -> CompRange | None:
    """Read the rendered compensation string only when the employer chose to show it."""
    if not job.shouldDisplayCompensationOnJobBoard or job.compensation is None:
        return None
    summary = (
        job.compensation.compensationTierSummary
        or job.compensation.scrapeableCompensationSalarySummary
    )
    if not summary:
        return None
    # Ashby renders an en dash and K-notation; the shared parser handles both and
    # refuses anything quoted per hour.
    return parse_comp(summary).comp


class AshbyAdapter:
    name = "ashby"

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    def board_url(self, token: str) -> str:
        return f"{BASE_URL}/{token}"

    def fetch(self, company: Company) -> list[RawPosting]:
        if not company.token:
            raise SourceError(f"{company.name}: no ashby token configured")

        try:
            result = self.http.get_json(
                self.board_url(company.token), params={"includeCompensation": "true"}
            )
        except FetchError as exc:
            if exc.status == 404:
                raise SourceDegraded(
                    f"{company.name}: ashby board '{company.token}' returned 404 "
                    f"— the token is probably wrong"
                ) from exc
            raise SourceError(f"{company.name}: {exc}") from exc

        try:
            board = AshbyBoard.model_validate(result.json_body)
        except ValidationError as exc:
            raise SourceDegraded(
                f"{company.name}: ashby response did not match the expected schema: {exc}"
            ) from exc

        postings: list[RawPosting] = []
        unlisted = 0
        skipped = 0
        for job in board.jobs:
            if not job.isListed:
                unlisted += 1
                continue
            try:
                postings.append(self._to_raw(job, company))
            except (ValidationError, ValueError) as exc:
                skipped += 1
                log.warning(
                    "skipping unparseable ashby job",
                    extra={"company": company.name, "job_id": job.id, "error": str(exc)},
                )

        log.info(
            "fetched ashby board",
            extra={
                "company": company.name,
                "jobs": len(postings),
                "unlisted": unlisted,
                "skipped": skipped,
                "cached": result.from_cache,
            },
        )
        return postings

    def _to_raw(self, job: AshbyJob, company: Company) -> RawPosting:
        extra: dict[str, Any] = {
            "team": job.team,
            "employment_type": job.employmentType,
            "is_remote": job.isRemote,
        }
        posted_at = _parse_timestamp(job.publishedAt)
        if posted_at is None:
            posted_at = _parse_timestamp(job.updatedAt)
            if posted_at is not None:
                extra["posted_at_is_updated_at"] = True

        return RawPosting(
            source=self.name,
            company=company.name,
            external_id=job.id,
            title=job.title,
            location=_location(job),
            url=job.jobUrl,
            description_html=job.descriptionHtml,
            description_text=job.descriptionPlain,
            posted_at=posted_at,
            updated_at=_parse_timestamp(job.updatedAt),
            departments=[job.department] if job.department else [],
            comp=_comp(job),
            raw=extra,
        )

    def board_identity(self, company: Company) -> str | None:
        """Ashby's public board API carries no employer name — nothing to verify against."""
        return None
