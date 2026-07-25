"""Greenhouse job board adapter.

Endpoints (public, unauthenticated, intended for job-board consumption):

    GET https://boards-api.greenhouse.io/v1/boards/{token}            -> board metadata
    GET https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true

Quirks handled here rather than downstream:

* ``content`` comes back HTML-*escaped* (``&lt;p&gt;``), so it needs one unescape pass
  before it is HTML at all.
* ``first_published`` is the posting date and is absent on older reqs; ``updated_at``
  is the only always-present timestamp, and it is not a posting date — when we fall
  back to it we say so with a flag rather than pretending it is the post date.
* ``pay_input_ranges`` exists only on boards whose owner enabled pay transparency.
  Absent means unknown, never zero.
"""

from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Any

from dateutil import parser as date_parser
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..http import FetchError, HttpClient
from ..logging import get_logger
from ..models import Company, CompRange, CompSource, RawPosting
from .base import SourceDegraded, SourceError

log = get_logger("source.greenhouse")

BASE_URL = "https://boards-api.greenhouse.io/v1/boards"


class _Named(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None


class _Office(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    location: str | None = None


class _PayRange(BaseModel):
    model_config = ConfigDict(extra="ignore")

    min_cents: int | None = None
    max_cents: int | None = None
    currency_type: str | None = None


class _Location(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None


class GreenhouseJob(BaseModel):
    """One entry of the ``jobs`` array.

    Everything except ``id``, ``title``, and ``absolute_url`` is optional — boards vary
    in which fields they populate, and a missing field must degrade, not crash.
    """

    model_config = ConfigDict(extra="ignore")

    id: int
    title: str
    absolute_url: str
    internal_job_id: int | None = None
    requisition_id: str | None = None
    location: _Location | None = None
    offices: list[_Office] = Field(default_factory=list)
    departments: list[_Named] = Field(default_factory=list)
    content: str | None = None
    updated_at: str | None = None
    first_published: str | None = None
    company_name: str | None = None
    pay_input_ranges: list[_PayRange] = Field(default_factory=list)


class GreenhouseJobsResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    jobs: list[GreenhouseJob] = Field(default_factory=list)


class GreenhouseBoard(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    content: str | None = None


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = date_parser.parse(value)
    except (ValueError, OverflowError, TypeError) as exc:
        log.debug("unparseable timestamp", extra={"value": value, "error": str(exc)})
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _pick_location(job: GreenhouseJob) -> str | None:
    if job.location and job.location.name:
        return job.location.name
    for office in job.offices:
        if office.location:
            return office.location
        if office.name:
            return office.name
    return None


def _pick_comp(job: GreenhouseJob) -> CompRange | None:
    """Only ever returns a PUBLISHED range. No inference happens here (spec §7.3)."""
    ranges = [r for r in job.pay_input_ranges if r.min_cents or r.max_cents]
    if not ranges:
        return None
    lows = [r.min_cents for r in ranges if r.min_cents]
    highs = [r.max_cents for r in ranges if r.max_cents]
    currency = next((r.currency_type for r in ranges if r.currency_type), "USD")
    return CompRange(
        low=min(lows) // 100 if lows else None,
        high=max(highs) // 100 if highs else None,
        currency=currency,
        source=CompSource.PUBLISHED,
    )


class GreenhouseAdapter:
    """Fetches every open posting on a company's Greenhouse board."""

    name = "greenhouse"

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    def jobs_url(self, token: str) -> str:
        return f"{BASE_URL}/{token}/jobs"

    def board_url(self, token: str) -> str:
        return f"{BASE_URL}/{token}"

    def fetch(self, company: Company) -> list[RawPosting]:
        if not company.token:
            raise SourceError(f"{company.name}: no greenhouse token configured")

        url = self.jobs_url(company.token)
        try:
            result = self.http.get_json(url, params={"content": "true"})
        except FetchError as exc:
            if exc.status == 404:
                raise SourceDegraded(
                    f"{company.name}: greenhouse board '{company.token}' returned 404 "
                    f"— the token is probably wrong"
                ) from exc
            raise SourceError(f"{company.name}: {exc}") from exc

        try:
            payload = GreenhouseJobsResponse.model_validate(result.json_body)
        except ValidationError as exc:
            raise SourceDegraded(
                f"{company.name}: greenhouse response did not match the expected schema: {exc}"
            ) from exc

        postings: list[RawPosting] = []
        skipped = 0
        for job in payload.jobs:
            try:
                postings.append(self._to_raw(job, company))
            except (ValidationError, ValueError) as exc:
                skipped += 1
                log.warning(
                    "skipping unparseable greenhouse job",
                    extra={"company": company.name, "job_id": job.id, "error": str(exc)},
                )

        if skipped:
            log.warning(
                "some greenhouse jobs were skipped",
                extra={"company": company.name, "skipped": skipped},
            )

        log.info(
            "fetched greenhouse board",
            extra={
                "company": company.name,
                "token": company.token,
                "jobs": len(postings),
                "cached": result.from_cache,
            },
        )
        return postings

    def _to_raw(self, job: GreenhouseJob, company: Company) -> RawPosting:
        # content is double-encoded: unescape once, then it is HTML.
        description_html = html.unescape(job.content) if job.content else None

        posted_at = _parse_timestamp(job.first_published)
        raw_extra: dict[str, Any] = {
            "requisition_id": job.requisition_id,
            "internal_job_id": job.internal_job_id,
            "company_name": job.company_name,
        }
        if posted_at is None:
            # Not a posting date — flagged so freshness filtering can distrust it.
            posted_at = _parse_timestamp(job.updated_at)
            raw_extra["posted_at_is_updated_at"] = True

        return RawPosting(
            source=self.name,
            company=company.name,
            external_id=str(job.id),
            title=job.title,
            location=_pick_location(job),
            url=job.absolute_url,
            description_html=description_html,
            posted_at=posted_at,
            updated_at=_parse_timestamp(job.updated_at),
            departments=[d.name for d in job.departments if d.name],
            offices=[o.name for o in job.offices if o.name],
            comp=_pick_comp(job),
            raw=raw_extra,
        )

    def board_identity(self, company: Company) -> str | None:
        """The employer name Greenhouse itself reports for this token."""
        if not company.token:
            return None
        try:
            result = self.http.get_json(self.board_url(company.token))
        except FetchError as exc:
            raise SourceDegraded(f"{company.name}: board metadata unavailable: {exc}") from exc
        try:
            board = GreenhouseBoard.model_validate(result.json_body)
        except ValidationError as exc:
            raise SourceDegraded(f"{company.name}: unexpected board metadata: {exc}") from exc
        return board.name
