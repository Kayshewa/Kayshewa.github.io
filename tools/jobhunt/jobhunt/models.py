"""Canonical domain models.

Every external payload is parsed into a Pydantic model before anything touches it —
no indexing into raw JSON dicts anywhere outside an adapter's parse step (spec §12).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator


class ATS(StrEnum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    SMARTRECRUITERS = "smartrecruiters"
    WORKABLE = "workable"
    WORKDAY = "workday"
    UNKNOWN = "unknown"


class Category(StrEnum):
    AI_SAAS = "ai_saas"
    OPERATOR_OEM = "operator_oem"
    STARTUP = "startup"
    CONSULTING = "consulting"


class RoleFamilyKey(StrEnum):
    """Keys defined in ``config/roles.yaml``. Kept in sync by a config test."""

    CUSTOMER_SUCCESS = "customer_success"
    INDUSTRY_SOLUTIONS = "industry_solutions"
    PROGRAM_PRODUCT = "program_product"
    DEPRIORITIZED_TECHNICAL = "deprioritized_technical"


class CompSource(StrEnum):
    PUBLISHED = "published"
    ESTIMATED = "estimated"
    UNKNOWN = "unknown"


class PostingStatus(StrEnum):
    ACTIVE = "active"
    CLOSED = "closed"
    SURFACED = "surfaced"
    DISMISSED = "dismissed"


class Company(BaseModel):
    """One row of ``config/companies.yaml``."""

    model_config = ConfigDict(frozen=True)

    name: str
    ats: ATS = ATS.UNKNOWN
    token: str | None = None
    category: Category = Category.AI_SAAS
    domain_relevance: float = Field(default=0.5, ge=0.0, le=1.0)
    enabled: bool = True
    token_verified: bool = False
    board_name: str | None = None
    notes: str = ""

    @property
    def fetchable(self) -> bool:
        """True when this company has enough configuration to attempt a fetch."""
        return self.enabled and self.ats is not ATS.UNKNOWN and bool(self.token)


class CompRange(BaseModel):
    """A compensation range. ``source`` is what makes it printable without ``[est.]``."""

    model_config = ConfigDict(frozen=True)

    low: int | None = None
    high: int | None = None
    currency: str = "USD"
    source: CompSource = CompSource.UNKNOWN

    @property
    def published(self) -> bool:
        return self.source is CompSource.PUBLISHED and (self.low is not None or self.high is not None)


class RawPosting(BaseModel):
    """An adapter's output: source-shaped, lightly typed, not yet canonical.

    Adapters keep their parsing quirks here so the normalizer stays boring.
    """

    model_config = ConfigDict(extra="forbid")

    source: str
    company: str
    external_id: str
    title: str
    location: str | None = None
    url: str
    description_html: str | None = None
    description_text: str | None = None
    posted_at: datetime | None = None
    updated_at: datetime | None = None
    departments: list[str] = Field(default_factory=list)
    offices: list[str] = Field(default_factory=list)
    comp: CompRange | None = None
    raw: dict[str, Any] = Field(default_factory=dict)

    @field_validator("title", "company", "external_id", "url")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be empty")
        return stripped


class Posting(BaseModel):
    """The canonical posting: what gets stored, filtered, scored, and surfaced."""

    model_config = ConfigDict(extra="forbid")

    id: str
    company: str
    company_token_verified: bool = False
    title: str
    normalized_title: str
    location: str | None = None
    url: HttpUrl
    source: str
    external_id: str
    posted_at: datetime | None = None
    first_seen: datetime
    last_seen: datetime
    description_text: str | None = None
    comp: CompRange = CompRange()
    status: PostingStatus = PostingStatus.ACTIVE
    flags: list[str] = Field(default_factory=list)
    rule_score: int | None = None
    final_score: int | None = None


class SourceHealth(BaseModel):
    """Per-company fetch outcome. A run reports these; it never dies on one."""

    model_config = ConfigDict(extra="forbid")

    source: str
    company: str
    ok: bool
    postings: int = 0
    error: str | None = None
    degraded: bool = False


class RunStats(BaseModel):
    """Summary of a single ``jobhunt run``."""

    model_config = ConfigDict(extra="forbid")

    started_at: datetime
    finished_at: datetime | None = None
    sources_ok: int = 0
    sources_failed: int = 0
    postings_seen: int = 0
    postings_new: int = 0
    errors: list[str] = Field(default_factory=list)
