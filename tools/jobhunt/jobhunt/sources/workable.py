"""Workable adapter.

    GET https://apply.workable.com/api/v1/widget/accounts/{token}?details=true

One of the two ATSes here that names the employer in its own payload (``name`` at the
top level), so ``sources check`` can verify a Workable token automatically.

Quirks handled here:

* ``details=true`` is what turns on ``description``/``requirements``; without it the
  body is empty and every posting scores as if it had no text.
* Location arrives as structured parts plus a ``workplace`` type; they are assembled
  into one string, and a non-US ``countryCode`` is left visible so the location filter
  can reject it.
* ``published_on`` is a bare date (no time, no zone).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from dateutil import parser as date_parser
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..http import FetchError, HttpClient
from ..logging import get_logger
from ..models import Company, RawPosting
from .base import SourceDegraded, SourceError

log = get_logger("source.workable")

BASE_URL = "https://apply.workable.com/api/v1/widget/accounts"


class _Location(BaseModel):
    model_config = ConfigDict(extra="ignore")

    city: str | None = None
    region: str | None = None
    country: str | None = None
    countryCode: str | None = None
    workplaceType: str | None = None


class WorkableJob(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | int | None = None
    shortcode: str
    title: str
    url: str
    application_url: str | None = None
    location: _Location = _Location()
    department: str | None = None
    description: str | None = None
    requirements: str | None = None
    benefits: str | None = None
    published_on: str | None = None
    created_at: str | None = None


class WorkableAccount(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    description: str | None = None
    jobs: list[WorkableJob] = Field(default_factory=list)


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = date_parser.parse(value)
    except (ValueError, OverflowError, TypeError) as exc:
        log.debug("unparseable workable timestamp", extra={"value": value, "error": str(exc)})
        return None
    # published_on is a bare date; dateutil returns it as midnight, which is fine —
    # freshness works in days.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _location(job: WorkableJob) -> str | None:
    loc = job.location
    parts: list[str] = []

    workplace = (loc.workplaceType or "").strip().lower()
    if workplace == "remote":
        parts.append("Remote")
    elif workplace == "hybrid":
        parts.append("Hybrid")

    place = ", ".join(part for part in (loc.city, loc.region) if part)
    if place:
        parts.append(place)
    elif loc.country:
        parts.append(loc.country)

    # Keep the country visible when it isn't the US, so the filter can act on it.
    if loc.countryCode and loc.countryCode.upper() not in {"US", "USA"} and loc.country:
        if loc.country not in " ".join(parts):
            parts.append(loc.country)

    return " - ".join(dict.fromkeys(parts)) or None


class WorkableAdapter:
    name = "workable"

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    def account_url(self, token: str) -> str:
        return f"{BASE_URL}/{token}"

    def _fetch_account(self, company: Company) -> WorkableAccount:
        if not company.token:
            raise SourceError(f"{company.name}: no workable token configured")

        try:
            result = self.http.get_json(
                self.account_url(company.token), params={"details": "true"}
            )
        except FetchError as exc:
            if exc.status in {403, 404}:
                raise SourceDegraded(
                    f"{company.name}: workable account '{company.token}' returned "
                    f"{exc.status} — the token is probably wrong"
                ) from exc
            raise SourceError(f"{company.name}: {exc}") from exc

        try:
            return WorkableAccount.model_validate(result.json_body)
        except ValidationError as exc:
            raise SourceDegraded(
                f"{company.name}: workable response did not match the expected schema: {exc}"
            ) from exc

    def fetch(self, company: Company) -> list[RawPosting]:
        account = self._fetch_account(company)

        postings: list[RawPosting] = []
        skipped = 0
        for job in account.jobs:
            try:
                postings.append(self._to_raw(job, company))
            except (ValidationError, ValueError) as exc:
                skipped += 1
                log.warning(
                    "skipping unparseable workable job",
                    extra={"company": company.name, "error": str(exc)},
                )

        log.info(
            "fetched workable account",
            extra={"company": company.name, "jobs": len(postings), "skipped": skipped},
        )
        return postings

    def _to_raw(self, job: WorkableJob, company: Company) -> RawPosting:
        html_parts = [
            part for part in (job.description, job.requirements, job.benefits) if part
        ]
        extra: dict[str, Any] = {
            "shortcode": job.shortcode,
            "workplace_type": job.location.workplaceType,
            "country_code": job.location.countryCode,
        }

        posted_at = _parse_timestamp(job.published_on)
        if posted_at is None:
            posted_at = _parse_timestamp(job.created_at)
            if posted_at is not None:
                extra["posted_at_is_updated_at"] = True

        return RawPosting(
            source=self.name,
            company=company.name,
            external_id=job.shortcode,
            title=job.title,
            location=_location(job),
            url=job.url,
            description_html="\n".join(html_parts) or None,
            posted_at=posted_at,
            departments=[job.department] if job.department else [],
            raw=extra,
        )

    def board_identity(self, company: Company) -> str | None:
        """Workable names the account owner, so a wrong token is detectable."""
        return self._fetch_account(company).name
