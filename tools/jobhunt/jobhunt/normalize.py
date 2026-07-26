"""RawPosting → canonical Posting, plus the dedup identity (spec §8).

The identity hash is the load-bearing part: the same req cross-posted to two boards must
collapse to one row, while two genuinely different reqs at one company must not. Titles
are normalized before hashing — seniority spelling, req numbers, and trailing location
suffixes all vary between boards for the same job.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime

from pydantic import HttpUrl

from .db import utcnow
from .models import Company, CompRange, Posting, RawPosting

# "Sr." / "Sr" / "Senior" are the same level; collapse so one board's spelling
# doesn't create a phantom second posting.
_SENIORITY_SYNONYMS = (
    (re.compile(r"\bsr\.?\b"), "senior"),
    (re.compile(r"\bjr\.?\b"), "junior"),
    (re.compile(r"\bmgr\.?\b"), "manager"),
    (re.compile(r"\bdir\.?\b"), "director"),
    (re.compile(r"\bprin\.?\b"), "principal"),
)

# Req numbers: "(R-12345)", "#4821", "- Req 12345", "[JR0092211]".
_REQ_PATTERNS = (
    re.compile(r"[\(\[\{][^)\]\}]*\b(?:req|r|jr|job|id)[-\s#]?\d+[^)\]\}]*[\)\]\}]", re.I),
    re.compile(r"\breq(?:uisition)?\s*#?\s*[-\w]*\d+\b", re.I),
    re.compile(r"#\s*\d{3,}\b"),
)

# Trailing location suffixes: "— Houston, TX", "- Remote (US)", "| Remote".
_TRAILING_LOCATION = re.compile(
    r"\s*[-–—|,]\s*(?:remote\b.*|houston\b.*|[a-z .']+,\s*[a-z]{2}(?:,\s*usa?)?)\s*$",
    re.I,
)

_PUNCT = re.compile(r"[^\w\s]")
_WHITESPACE = re.compile(r"\s+")

_HTML_TAG = re.compile(r"<[^>]+>")
_HTML_BLOCK_BREAK = re.compile(r"</(?:p|div|li|h[1-6]|tr)>|<br\s*/?>", re.I)

_ENTITIES = {
    "&amp;": "&",
    "&lt;": "<",
    "&gt;": ">",
    "&quot;": '"',
    "&#39;": "'",
    "&apos;": "'",
    "&nbsp;": " ",
    "&ndash;": "–",
    "&mdash;": "—",
    "&rsquo;": "'",
    "&lsquo;": "'",
    "&ldquo;": '"',
    "&rdquo;": '"',
}


def html_to_text(html: str | None) -> str | None:
    """Flatten a job description to plain text.

    Deliberately not a full HTML parser — ATS descriptions are simple markup, and the
    text is only ever used for keyword matching and as LLM input.
    """
    if html is None:
        return None
    text = _HTML_BLOCK_BREAK.sub("\n", html)
    text = _HTML_TAG.sub(" ", text)
    for entity, replacement in _ENTITIES.items():
        text = text.replace(entity, replacement)
    text = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), text)
    text = unicodedata.normalize("NFKC", text)
    lines = [_WHITESPACE.sub(" ", line).strip() for line in text.split("\n")]
    cleaned = "\n".join(line for line in lines if line)
    return cleaned or None


def normalize_title(title: str) -> str:
    """Lowercase, drop req numbers and trailing locations, collapse seniority spellings."""
    text = unicodedata.normalize("NFKC", title).lower()
    for pattern in _REQ_PATTERNS:
        text = pattern.sub(" ", text)
    # Location suffixes can stack ("Senior CSM - Houston, TX - Remote").
    previous = None
    while previous != text:
        previous = text
        text = _TRAILING_LOCATION.sub("", text)
    for pattern, replacement in _SENIORITY_SYNONYMS:
        text = pattern.sub(replacement, text)
    text = _PUNCT.sub(" ", text)
    return _WHITESPACE.sub(" ", text).strip()


def normalize_location(location: str | None) -> str | None:
    if location is None:
        return None
    cleaned = _WHITESPACE.sub(" ", unicodedata.normalize("NFKC", location)).strip(" ,;-")
    return cleaned or None


def _location_key(location: str | None) -> str:
    """Coarse location key for hashing.

    Any flavour of remote collapses to "remote" so "Remote - US" and "Remote (USA)"
    don't split one req into two rows.
    """
    if not location:
        return ""
    lowered = location.lower()
    if "remote" in lowered:
        return "remote"
    text = _PUNCT.sub(" ", lowered)
    return _WHITESPACE.sub(" ", text).strip()


def posting_id(company: str, title: str, location: str | None) -> str:
    """Stable dedup identity: sha256(company + normalized title + coarse location)."""
    parts = (company.strip().lower(), normalize_title(title), _location_key(location))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def to_posting(
    raw: RawPosting,
    company: Company,
    *,
    now: datetime | None = None,
) -> Posting:
    """Map an adapter's RawPosting onto the canonical model."""
    stamp = now or utcnow()
    location = normalize_location(raw.location)
    description = raw.description_text or html_to_text(raw.description_html)

    flags: list[str] = []
    if not company.token_verified:
        flags.append("unverified_source")
    if raw.raw.get("posted_at_is_updated_at"):
        # posted_at is really updated_at — freshness filtering must not treat it
        # as a true posting date.
        flags.append("posted_at_approximate")

    return Posting(
        id=posting_id(company.name, raw.title, location),
        company=company.name,
        company_token_verified=company.token_verified,
        title=raw.title.strip(),
        normalized_title=normalize_title(raw.title),
        location=location,
        url=HttpUrl(raw.url),
        source=raw.source,
        external_id=raw.external_id,
        posted_at=raw.posted_at,
        first_seen=stamp,
        last_seen=stamp,
        description_text=description,
        comp=raw.comp or CompRange(),
        flags=flags,
    )
