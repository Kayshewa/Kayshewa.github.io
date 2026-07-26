"""SmartRecruiters adapter.

    GET https://api.smartrecruiters.com/v1/companies/{token}/postings?limit=100&offset=0

Names the employer in every posting (``company.name``), so a wrong token is detectable.

The awkward part: the list endpoint carries **no job description**. Descriptions live on
a per-posting detail endpoint, so a full fetch costs one request per posting — at the
1 req/sec etiquette limit, a 200-posting board would take three minutes on its own.
The adapter therefore fetches details for at most ``max_details`` postings and marks
the rest so scoring knows the body is missing rather than empty. Bounded, visible, and
tunable beats either extreme.
"""

from __future__ import annotations

from typing import Any

from dateutil import parser as date_parser
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..http import FetchError, HttpClient
from ..logging import get_logger
from ..models import Company, RawPosting
from .base import SourceDegraded, SourceError

log = get_logger("source.smartrecruiters")

BASE_URL = "https://api.smartrecruiters.com/v1/companies"

PAGE_SIZE = 100
MAX_PAGES = 10
DEFAULT_MAX_DETAILS = 25


class _CompanyRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    identifier: str | None = None
    name: str | None = None


class _Location(BaseModel):
    model_config = ConfigDict(extra="ignore")

    city: str | None = None
    region: str | None = None
    country: str | None = None
    remote: bool = False


class _Label(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str | None = None


class SmartRecruitersPosting(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    uuid: str | None = None
    refNumber: str | None = None
    company: _CompanyRef = _CompanyRef()
    location: _Location = _Location()
    department: _Label | None = None
    function: _Label | None = None
    releasedDate: str | None = None
    postingUrl: str | None = None
    applyUrl: str | None = None
    ref: str | None = None


class SmartRecruitersPage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    offset: int = 0
    limit: int = 0
    totalFound: int = 0
    content: list[SmartRecruitersPosting] = Field(default_factory=list)


class _JobAdSection(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str | None = None
    text: str | None = None


class _JobAdSections(BaseModel):
    model_config = ConfigDict(extra="ignore")

    companyDescription: _JobAdSection | None = None
    jobDescription: _JobAdSection | None = None
    qualifications: _JobAdSection | None = None
    additionalInformation: _JobAdSection | None = None


class _JobAd(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sections: _JobAdSections = _JobAdSections()


class SmartRecruitersDetail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    jobAd: _JobAd = _JobAd()


def _location(posting: SmartRecruitersPosting) -> str | None:
    loc = posting.location
    parts: list[str] = []
    if loc.remote:
        parts.append("Remote")
    place = ", ".join(part for part in (loc.city, loc.region) if part)
    if place:
        parts.append(place)
    elif loc.country:
        parts.append(loc.country)
    if loc.country and loc.country.upper() not in {"US", "USA"} and loc.country not in " ".join(parts):
        parts.append(loc.country)
    return " - ".join(dict.fromkeys(parts)) or None


class SmartRecruitersAdapter:
    name = "smartrecruiters"

    def __init__(self, http: HttpClient, *, max_details: int = DEFAULT_MAX_DETAILS) -> None:
        self.http = http
        self.max_details = max_details

    def postings_url(self, token: str) -> str:
        return f"{BASE_URL}/{token}/postings"

    def detail_url(self, token: str, posting_id: str) -> str:
        return f"{BASE_URL}/{token}/postings/{posting_id}"

    def _fetch_page(self, company: Company, token: str, offset: int) -> SmartRecruitersPage:
        try:
            result = self.http.get_json(
                self.postings_url(token), params={"limit": str(PAGE_SIZE), "offset": str(offset)}
            )
        except FetchError as exc:
            if exc.status in {403, 404}:
                raise SourceDegraded(
                    f"{company.name}: smartrecruiters company '{token}' returned "
                    f"{exc.status} — the token is probably wrong"
                ) from exc
            raise SourceError(f"{company.name}: {exc}") from exc

        try:
            return SmartRecruitersPage.model_validate(result.json_body)
        except ValidationError as exc:
            raise SourceDegraded(
                f"{company.name}: smartrecruiters response did not match the expected schema: {exc}"
            ) from exc

    def fetch(self, company: Company) -> list[RawPosting]:
        if not company.token:
            raise SourceError(f"{company.name}: no smartrecruiters token configured")
        token = company.token

        entries: list[SmartRecruitersPosting] = []
        offset = 0
        for _ in range(MAX_PAGES):
            page = self._fetch_page(company, token, offset)
            entries.extend(page.content)
            offset += max(len(page.content), 1)
            if not page.content or offset >= page.totalFound:
                break
        else:
            log.warning(
                "smartrecruiters paging hit the page cap",
                extra={"company": company.name, "collected": len(entries)},
            )

        postings: list[RawPosting] = []
        details_fetched = 0
        for entry in entries:
            description: str | None = None
            truncated = False
            if details_fetched < self.max_details:
                description = self._fetch_detail(company, token, entry.id)
                details_fetched += 1
            else:
                truncated = True

            try:
                postings.append(self._to_raw(entry, company, description, truncated))
            except (ValidationError, ValueError) as exc:
                log.warning(
                    "skipping unparseable smartrecruiters posting",
                    extra={"company": company.name, "id": entry.id, "error": str(exc)},
                )

        if len(entries) > self.max_details:
            log.warning(
                "description fetch capped — some postings scored without a body",
                extra={
                    "company": company.name,
                    "postings": len(entries),
                    "details": self.max_details,
                },
            )

        log.info(
            "fetched smartrecruiters board",
            extra={"company": company.name, "jobs": len(postings), "details": details_fetched},
        )
        return postings

    def _fetch_detail(self, company: Company, token: str, posting_id: str) -> str | None:
        """Best effort — a missing description degrades the score, it doesn't fail the run."""
        try:
            result = self.http.get_json(self.detail_url(token, posting_id))
            detail = SmartRecruitersDetail.model_validate(result.json_body)
        except (FetchError, ValidationError) as exc:
            log.debug(
                "smartrecruiters detail unavailable",
                extra={"company": company.name, "id": posting_id, "error": str(exc)},
            )
            return None

        sections = detail.jobAd.sections
        parts = [
            section.text
            for section in (
                sections.jobDescription,
                sections.qualifications,
                sections.additionalInformation,
            )
            if section and section.text
        ]
        return "\n".join(parts) or None

    def _to_raw(
        self,
        posting: SmartRecruitersPosting,
        company: Company,
        description_html: str | None,
        truncated: bool,
    ) -> RawPosting:
        extra: dict[str, Any] = {
            "ref_number": posting.refNumber,
            "reported_company": posting.company.name,
            "function": posting.function.label if posting.function else None,
        }
        if truncated:
            extra["description_not_fetched"] = True

        posted_at = None
        if posting.releasedDate:
            try:
                posted_at = date_parser.parse(posting.releasedDate)
            except (ValueError, OverflowError, TypeError) as exc:
                log.debug(
                    "unparseable smartrecruiters date",
                    extra={"value": posting.releasedDate, "error": str(exc)},
                )

        url = posting.postingUrl or posting.applyUrl
        if not url:
            raise ValueError(f"posting {posting.id} has no public URL")

        return RawPosting(
            source=self.name,
            company=company.name,
            external_id=posting.id,
            title=posting.name,
            location=_location(posting),
            url=url,
            description_html=description_html,
            posted_at=posted_at,
            departments=[posting.department.label] if posting.department and posting.department.label else [],
            raw=extra,
        )

    def board_identity(self, company: Company) -> str | None:
        """Every posting names its owner, so one page is enough to verify the token."""
        if not company.token:
            return None
        page = self._fetch_page(company, company.token, 0)
        for posting in page.content:
            if posting.company.name:
                return posting.company.name
        return None
