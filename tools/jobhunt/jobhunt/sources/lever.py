"""Lever adapter.

    GET https://api.lever.co/v0/postings/{token}?mode=json

Returns a bare JSON *array* — no envelope, no metadata, and no employer name anywhere
in the payload. That last point matters: ``board_identity`` returns ``None``, so
``sources check`` cannot auto-verify a Lever token and will ask for a human look
instead of silently trusting it.

Quirks handled here:

* ``createdAt`` is epoch **milliseconds**, not seconds — off by a factor of 1000 is the
  difference between 2026 and 1970.
* ``workplaceType`` ("remote"/"onsite"/"hybrid") is separate from
  ``categories.location``; a remote job often still names an office, so the two are
  merged into one location string the classifier can read.
* ``salaryRange.interval`` distinguishes annual from hourly. Anything not annual is
  dropped rather than annualized.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..http import FetchError, HttpClient
from ..logging import get_logger
from ..models import Company, CompRange, CompSource, RawPosting
from .base import SourceDegraded, SourceError

log = get_logger("source.lever")

BASE_URL = "https://api.lever.co/v0/postings"

_ANNUAL_INTERVALS = frozenset({"per-year-salary", "per-year", "yearly", "annual"})


class _Categories(BaseModel):
    model_config = ConfigDict(extra="ignore")

    commitment: str | None = None
    department: str | None = None
    location: str | None = None
    team: str | None = None
    allLocations: list[str] = Field(default_factory=list)


class _SalaryRange(BaseModel):
    model_config = ConfigDict(extra="ignore")

    min: float | None = None
    max: float | None = None
    currency: str | None = None
    interval: str | None = None


class LeverPosting(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    text: str
    hostedUrl: str
    applyUrl: str | None = None
    categories: _Categories = _Categories()
    createdAt: int | None = None
    description: str | None = None
    descriptionPlain: str | None = None
    additional: str | None = None
    additionalPlain: str | None = None
    salaryRange: _SalaryRange | None = None
    workplaceType: str | None = None
    country: str | None = None


def _from_epoch_ms(value: int | None) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        log.debug("unparseable lever timestamp", extra={"value": value, "error": str(exc)})
        return None


def _location(posting: LeverPosting) -> str | None:
    parts: list[str] = []
    workplace = (posting.workplaceType or "").strip().lower()
    if workplace == "remote":
        parts.append("Remote")
    elif workplace == "hybrid":
        parts.append("Hybrid")

    named = posting.categories.location or (
        posting.categories.allLocations[0] if posting.categories.allLocations else None
    )
    if named:
        parts.append(named)

    if not parts:
        return None
    return " - ".join(dict.fromkeys(parts))


def _comp(posting: LeverPosting) -> CompRange | None:
    salary = posting.salaryRange
    if salary is None or (salary.min is None and salary.max is None):
        return None

    interval = (salary.interval or "").strip().lower()
    if interval and interval not in _ANNUAL_INTERVALS:
        # Hourly or monthly. Converting would be a guess dressed as a fact.
        log.debug("skipping non-annual lever salary", extra={"interval": interval})
        return None

    return CompRange(
        low=int(salary.min) if salary.min else None,
        high=int(salary.max) if salary.max else None,
        currency=salary.currency or "USD",
        source=CompSource.PUBLISHED,
    )


class LeverAdapter:
    name = "lever"

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    def postings_url(self, token: str) -> str:
        return f"{BASE_URL}/{token}"

    def fetch(self, company: Company) -> list[RawPosting]:
        if not company.token:
            raise SourceError(f"{company.name}: no lever token configured")

        try:
            result = self.http.get_json(
                self.postings_url(company.token), params={"mode": "json"}
            )
        except FetchError as exc:
            if exc.status == 404:
                raise SourceDegraded(
                    f"{company.name}: lever board '{company.token}' returned 404 "
                    f"— the token is probably wrong"
                ) from exc
            raise SourceError(f"{company.name}: {exc}") from exc

        body = result.json_body
        if not isinstance(body, list):
            raise SourceDegraded(
                f"{company.name}: lever returned {type(body).__name__}, expected a JSON array"
            )

        postings: list[RawPosting] = []
        skipped = 0
        for entry in body:
            try:
                parsed = LeverPosting.model_validate(entry)
                postings.append(self._to_raw(parsed, company))
            except (ValidationError, ValueError) as exc:
                skipped += 1
                log.warning(
                    "skipping unparseable lever posting",
                    extra={"company": company.name, "error": str(exc)},
                )

        if skipped:
            log.warning(
                "some lever postings were skipped",
                extra={"company": company.name, "skipped": skipped},
            )

        log.info(
            "fetched lever board",
            extra={"company": company.name, "jobs": len(postings), "cached": result.from_cache},
        )
        return postings

    def _to_raw(self, posting: LeverPosting, company: Company) -> RawPosting:
        html_parts = [part for part in (posting.description, posting.additional) if part]
        text_parts = [part for part in (posting.descriptionPlain, posting.additionalPlain) if part]

        extra: dict[str, Any] = {
            "commitment": posting.categories.commitment,
            "team": posting.categories.team,
            "workplace_type": posting.workplaceType,
            "country": posting.country,
        }

        return RawPosting(
            source=self.name,
            company=company.name,
            external_id=posting.id,
            title=posting.text,
            location=_location(posting),
            url=posting.hostedUrl,
            description_html="\n".join(html_parts) or None,
            description_text="\n\n".join(text_parts) or None,
            posted_at=_from_epoch_ms(posting.createdAt),
            departments=[posting.categories.department] if posting.categories.department else [],
            comp=_comp(posting),
            raw=extra,
        )

    def board_identity(self, company: Company) -> str | None:
        """Lever's public API exposes no employer name — nothing to verify against."""
        return None
