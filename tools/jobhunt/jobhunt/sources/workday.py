"""Workday adapter — Tier 2, explicitly best-effort (spec §5.2).

    POST https://{tenant}.wd{N}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
    body: {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}

Most of the large industrials on the watchlist run Workday, and it is the least
cooperative source here:

* The token is not one string but three — tenant, data-center number, and site — and
  none of them is derivable from the company name. The registry stores them as
  ``tenant:wdN:site`` and a malformed value fails loudly rather than guessing.
* The listing carries no description and no real posting date, only rendered text like
  "Posted 30+ Days Ago". That is parsed to an approximate date and flagged as such —
  never presented as a posting date.
* Descriptions and true ``startDate`` values live on a per-job detail endpoint, fetched
  for at most ``max_details`` jobs to bound run time.
* Tenants differ in whether ``externalPath`` already includes the locale and site, so
  URL construction handles both shapes.

A 404 here means the tenant/site pair is wrong, which is a configuration error, not a
transient failure — it degrades the source rather than aborting the run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from dateutil import parser as date_parser
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..http import FetchError, HttpClient
from ..logging import get_logger
from ..models import Company, RawPosting
from .base import SourceDegraded, SourceError

log = get_logger("source.workday")

PAGE_SIZE = 20
MAX_PAGES = 10
DEFAULT_MAX_DETAILS = 25

_TOKEN_PATTERN = re.compile(r"^(?P<tenant>[\w-]+):wd(?P<dc>\d+):(?P<site>[\w-]+)$", re.IGNORECASE)

_RELATIVE_DATE = re.compile(
    r"posted\s+(?:(?P<today>today)|(?P<yesterday>yesterday)|(?P<n>\d+)\+?\s*(?P<unit>day|days|month|months)\s*ago)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class WorkdayTarget:
    tenant: str
    data_center: str
    site: str

    @property
    def host(self) -> str:
        return f"https://{self.tenant}.wd{self.data_center}.myworkdayjobs.com"

    @property
    def jobs_url(self) -> str:
        return f"{self.host}/wday/cxs/{self.tenant}/{self.site}/jobs"

    def detail_url(self, external_path: str) -> str:
        return f"{self.host}/wday/cxs/{self.tenant}/{self.site}{external_path}"


def parse_token(token: str | None, company_name: str) -> WorkdayTarget:
    """Split ``tenant:wdN:site``. A wrong shape is a config error, said plainly."""
    if not token:
        raise SourceError(f"{company_name}: no workday token configured")
    match = _TOKEN_PATTERN.match(token.strip())
    if not match:
        raise SourceError(
            f"{company_name}: workday token '{token}' is malformed — "
            f"expected 'tenant:wdN:site' (e.g. 'examplecorp:wd5:External_Careers')"
        )
    return WorkdayTarget(
        tenant=match.group("tenant"),
        data_center=match.group("dc"),
        site=match.group("site"),
    )


class WorkdayJobPosting(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str
    externalPath: str
    locationsText: str | None = None
    postedOn: str | None = None
    bulletFields: list[str] = Field(default_factory=list)


class WorkdayJobsResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    total: int = 0
    jobPostings: list[WorkdayJobPosting] = Field(default_factory=list)


class _JobPostingInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    jobDescription: str | None = None
    startDate: str | None = None
    jobReqId: str | None = None
    timeType: str | None = None
    remoteType: str | None = None
    externalUrl: str | None = None


class WorkdayJobDetail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    jobPostingInfo: _JobPostingInfo = _JobPostingInfo()


def parse_relative_date(text: str | None, *, now: datetime | None = None) -> datetime | None:
    """Turn "Posted 5 Days Ago" into a date. Always approximate — never a post date."""
    if not text:
        return None
    stamp = now or datetime.now(timezone.utc)
    match = _RELATIVE_DATE.search(text)
    if not match:
        return None
    if match.group("today"):
        return stamp
    if match.group("yesterday"):
        return stamp - timedelta(days=1)

    count = int(match.group("n"))
    unit = (match.group("unit") or "").lower()
    days = count * 30 if unit.startswith("month") else count
    return stamp - timedelta(days=days)


class WorkdayAdapter:
    name = "workday"

    def __init__(self, http: HttpClient, *, max_details: int = DEFAULT_MAX_DETAILS) -> None:
        self.http = http
        self.max_details = max_details

    def fetch(self, company: Company) -> list[RawPosting]:
        target = parse_token(company.token, company.name)
        now = datetime.now(timezone.utc)

        entries: list[WorkdayJobPosting] = []
        offset = 0
        for _ in range(MAX_PAGES):
            page = self._fetch_page(company, target, offset)
            entries.extend(page.jobPostings)
            offset += max(len(page.jobPostings), 1)
            if not page.jobPostings or offset >= page.total:
                break
        else:
            log.warning(
                "workday paging hit the page cap",
                extra={"company": company.name, "collected": len(entries)},
            )

        postings: list[RawPosting] = []
        details_fetched = 0
        for entry in entries:
            detail: WorkdayJobDetail | None = None
            if details_fetched < self.max_details:
                detail = self._fetch_detail(company, target, entry.externalPath)
                details_fetched += 1

            try:
                postings.append(self._to_raw(entry, company, target, detail, now))
            except (ValidationError, ValueError) as exc:
                log.warning(
                    "skipping unparseable workday posting",
                    extra={"company": company.name, "title": entry.title, "error": str(exc)},
                )

        log.info(
            "fetched workday site",
            extra={
                "company": company.name,
                "tenant": target.tenant,
                "site": target.site,
                "jobs": len(postings),
                "details": details_fetched,
            },
        )
        return postings

    def _fetch_page(
        self, company: Company, target: WorkdayTarget, offset: int
    ) -> WorkdayJobsResponse:
        body: dict[str, Any] = {
            "appliedFacets": {},
            "limit": PAGE_SIZE,
            "offset": offset,
            "searchText": "",
        }
        try:
            result = self.http.post_json(target.jobs_url, body=body)
        except FetchError as exc:
            if exc.status in {400, 403, 404}:
                raise SourceDegraded(
                    f"{company.name}: workday {target.tenant}/{target.site} returned "
                    f"{exc.status} — tenant or site is probably wrong"
                ) from exc
            raise SourceError(f"{company.name}: {exc}") from exc

        try:
            return WorkdayJobsResponse.model_validate(result.json_body)
        except ValidationError as exc:
            raise SourceDegraded(
                f"{company.name}: workday response did not match the expected schema: {exc}"
            ) from exc

    def _fetch_detail(
        self, company: Company, target: WorkdayTarget, external_path: str
    ) -> WorkdayJobDetail | None:
        try:
            result = self.http.get_json(target.detail_url(external_path))
            return WorkdayJobDetail.model_validate(result.json_body)
        except (FetchError, ValidationError) as exc:
            log.debug(
                "workday detail unavailable",
                extra={"company": company.name, "path": external_path, "error": str(exc)},
            )
            return None

    def _job_url(self, target: WorkdayTarget, external_path: str) -> str:
        path = external_path if external_path.startswith("/") else f"/{external_path}"
        # Some tenants return a path already scoped to the locale and site; others
        # return a bare /job/... that needs both prepended.
        if path.startswith("/job/"):
            return f"{target.host}/en-US/{target.site}{path}"
        return f"{target.host}{path}"

    def _to_raw(
        self,
        entry: WorkdayJobPosting,
        company: Company,
        target: WorkdayTarget,
        detail: WorkdayJobDetail | None,
        now: datetime,
    ) -> RawPosting:
        info = detail.jobPostingInfo if detail else _JobPostingInfo()
        extra: dict[str, Any] = {
            "tenant": target.tenant,
            "site": target.site,
            "req_id": info.jobReqId or (entry.bulletFields[0] if entry.bulletFields else None),
            "remote_type": info.remoteType,
        }

        posted_at: datetime | None = None
        if info.startDate:
            try:
                parsed = date_parser.parse(info.startDate)
                posted_at = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except (ValueError, OverflowError, TypeError) as exc:
                log.debug(
                    "unparseable workday startDate",
                    extra={"value": info.startDate, "error": str(exc)},
                )

        if posted_at is None:
            posted_at = parse_relative_date(entry.postedOn, now=now)
            if posted_at is not None:
                # "Posted 30+ Days Ago" is a bucket, not a date.
                extra["posted_at_is_updated_at"] = True
                extra["posted_on_text"] = entry.postedOn

        if detail is None:
            extra["description_not_fetched"] = True

        location = entry.locationsText
        if info.remoteType and "remote" in info.remoteType.lower():
            location = f"Remote - {location}" if location else "Remote"

        return RawPosting(
            source=self.name,
            company=company.name,
            external_id=entry.externalPath,
            title=entry.title,
            location=location,
            url=info.externalUrl or self._job_url(target, entry.externalPath),
            description_html=info.jobDescription,
            posted_at=posted_at,
            raw=extra,
        )

    def board_identity(self, company: Company) -> str | None:
        """Workday exposes no employer name — the tenant string is all there is."""
        return None
