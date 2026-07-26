"""Resolve which ATS a company uses, and on which token.

Most of the watchlist is unusable for a reason that has nothing to do with the code:
the ATS token is unknown, so there is nothing to fetch. Resolving those by hand is
slow, and resolving them by guessing is worse than leaving them blank — spec §13 is
explicit that a wrong token returns another employer's jobs and poisons the digest
without any visible error.

So this module **proposes and never records**. Every proposal carries the evidence it
was made from, and the two ways of getting one are ordered by how much that evidence is
worth:

1. **Careers-page sniffing** — fetch the employer's own careers page and read the ATS
   token out of the links or embeds it already contains. The employer is asserting the
   token themselves, so a match here is near-certain. This reads one page to find the
   official API; it is not scraping listings, and it touches none of the job boards
   the spec rules out.
2. **Token probing** — derive slug candidates from the company name and ask each ATS
   whether such a board exists. A hit means *a* board exists, which is much weaker:
   "delta" resolves on several ATSes and belongs to a different employer on each. Only
   boards that name their own owner can be corroborated automatically, and the rest
   are reported as needing a human look.

``jobhunt companies verify`` remains the only way a token becomes trusted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from .http import FetchError, HttpClient
from .logging import get_logger
from .models import ATS, Company
from .sources import SELF_IDENTIFYING, adapter_for
from .sources.base import SourceError

log = get_logger("discover")


class Evidence(StrEnum):
    """How a proposal was arrived at, worst-to-best in trust order."""

    #: A board with this token exists, but nothing ties it to this employer.
    BOARD_EXISTS = "board exists"
    #: A board exists and its posting count suggests a real, active employer.
    BOARD_HAS_JOBS = "board has jobs"
    #: The board names an owner, and that name matches the company.
    NAME_MATCH = "board names this employer"
    #: The board names an owner, and it is somebody else. Never propose these.
    NAME_MISMATCH = "board names a different employer"
    #: The employer's own careers page links to this board.
    CAREERS_PAGE = "linked from the company careers page"


#: Evidence strong enough to be worth showing. A name mismatch is recorded so the
#: caller can say *why* a plausible-looking token was rejected, but never proposed.
PROPOSABLE = frozenset(
    {
        Evidence.CAREERS_PAGE,
        Evidence.NAME_MATCH,
        Evidence.BOARD_HAS_JOBS,
        Evidence.BOARD_EXISTS,
    }
)

_RANK = {
    Evidence.CAREERS_PAGE: 0,
    Evidence.NAME_MATCH: 1,
    Evidence.BOARD_HAS_JOBS: 2,
    Evidence.BOARD_EXISTS: 3,
    Evidence.NAME_MISMATCH: 4,
}


@dataclass(slots=True)
class Proposal:
    """One candidate (ats, token) pair for a company, with the evidence behind it."""

    company: str
    ats: ATS
    token: str
    evidence: Evidence
    board_name: str | None = None
    postings: int | None = None
    detail: str = ""

    @property
    def proposable(self) -> bool:
        return self.evidence in PROPOSABLE

    @property
    def rank(self) -> int:
        return _RANK[self.evidence]

    def as_command(self) -> str:
        """The exact command a reader would run to accept this proposal."""
        return (
            f'jobhunt companies add "{self.company}" '
            f"--ats {self.ats.value} --token {self.token}"
        )


@dataclass(slots=True)
class DiscoveryResult:
    company: str
    proposals: list[Proposal] = field(default_factory=list)
    rejected: list[Proposal] = field(default_factory=list)
    tried: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def best(self) -> Proposal | None:
        return self.proposals[0] if self.proposals else None


# ---- careers-page sniffing -------------------------------------------------

#: Each ATS's public board URL shape, as it appears in an employer's careers page —
#: in an anchor, an iframe src, or an embed script. Captured group is the token.
#:
#: These are deliberately anchored to the ATS's own hostnames. Matching a bare slug
#: anywhere in the page would produce confident-looking nonsense.
_SIGNATURES: tuple[tuple[ATS, re.Pattern[str]], ...] = (
    (ATS.GREENHOUSE, re.compile(r"boards\.greenhouse\.io/embed/job_board(?:/js)?\?for=([a-z0-9_-]+)", re.I)),
    (ATS.GREENHOUSE, re.compile(r"boards\.greenhouse\.io/([a-z0-9_-]+)", re.I)),
    (ATS.GREENHOUSE, re.compile(r"job-boards\.greenhouse\.io/([a-z0-9_-]+)", re.I)),
    (ATS.GREENHOUSE, re.compile(r"boards-api\.greenhouse\.io/v1/boards/([a-z0-9_-]+)", re.I)),
    (ATS.LEVER, re.compile(r"jobs\.lever\.co/([a-z0-9_-]+)", re.I)),
    (ATS.LEVER, re.compile(r"api\.lever\.co/v0/postings/([a-z0-9_-]+)", re.I)),
    (ATS.ASHBY, re.compile(r"jobs\.ashbyhq\.com/([a-z0-9_.-]+)", re.I)),
    (ATS.ASHBY, re.compile(r"api\.ashbyhq\.com/posting-api/job-board/([a-z0-9_.-]+)", re.I)),
    (ATS.WORKABLE, re.compile(r"apply\.workable\.com/(?:api/v1/widget/accounts/)?([a-z0-9_-]+)", re.I)),
    (ATS.SMARTRECRUITERS, re.compile(r"careers\.smartrecruiters\.com/([a-z0-9_-]+)", re.I)),
    (ATS.SMARTRECRUITERS, re.compile(r"api\.smartrecruiters\.com/v1/companies/([a-z0-9_-]+)", re.I)),
    # Workday encodes tenant, data centre, and site in the host and path, and the
    # adapter's token format is "tenant:wdN:site" — so all three have to be captured.
    (ATS.WORKDAY, re.compile(r"([a-z0-9_-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([a-z0-9_-]+)", re.I)),
)

#: Slugs that appear on ATS hostnames without being anybody's board token.
_NOT_TOKENS = frozenset({"embed", "api", "www", "job_board", "search", "static", "assets"})


def sniff_careers_page(html_text: str) -> list[tuple[ATS, str]]:
    """Read ATS tokens out of an employer's careers page markup.

    Returns every distinct (ats, token) pair the page asserts, in the order found.
    The employer publishing the link is the strongest evidence available short of
    asking them, because it is the same link they expect applicants to use.
    """
    found: list[tuple[ATS, str]] = []
    seen: set[tuple[ATS, str]] = set()

    for ats, pattern in _SIGNATURES:
        for match in pattern.finditer(html_text):
            if ats is ATS.WORKDAY:
                tenant, data_centre, site = match.groups()
                token = f"{tenant.lower()}:{data_centre.lower()}:{site}"
            else:
                token = match.group(1)
                if token.lower() in _NOT_TOKENS:
                    continue
            key = (ats, token)
            if key in seen:
                continue
            seen.add(key)
            found.append(key)
    return found


# ---- token probing ---------------------------------------------------------

#: Suffixes employers routinely drop from their board slug.
_DROPPABLE = (
    "inc", "llc", "ltd", "limited", "corp", "corporation", "plc", "company",
    "technologies", "technology", "software", "labs", "group", "holdings",
    "international", "systems", "solutions", "energy", "digital",
)


def slug_candidates(name: str, *, limit: int = 6) -> list[str]:
    """Plausible board slugs for a company name, most likely first.

    Kept deliberately small. Every candidate is a live request against somebody's API,
    and a long tail of increasingly unlikely slugs is how you end up matching an
    unrelated employer who happens to own a short name.
    """
    cleaned = re.sub(r"[^a-z0-9\s-]", " ", name.lower())
    words = [w for w in cleaned.split() if w]
    if not words:
        return []

    candidates: list[str] = ["".join(words)]
    if len(words) > 1:
        candidates.append("-".join(words))

    trimmed = list(words)
    while len(trimmed) > 1 and trimmed[-1] in _DROPPABLE:
        trimmed.pop()
    if trimmed != words:
        candidates.append("".join(trimmed))
        if len(trimmed) > 1:
            candidates.append("-".join(trimmed))

    if len(words) > 1:
        candidates.append(words[0])

    deduped: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in deduped:
            deduped.append(candidate)
    return deduped[:limit]


def _probe(
    http: HttpClient,
    company_name: str,
    ats: ATS,
    token: str,
) -> Proposal | None:
    """Ask one ATS whether ``token`` is a board, and who it belongs to."""
    adapter_cls = adapter_for(ats)
    if adapter_cls is None:
        return None

    probe_company = Company(name=company_name, ats=ats, token=token)
    adapter = adapter_cls(http)

    if ats in SELF_IDENTIFYING:
        try:
            identity = adapter.board_identity(probe_company)
        except SourceError:
            return None
        if identity is None:
            return None
        evidence = (
            Evidence.NAME_MATCH if names_match(company_name, identity)
            else Evidence.NAME_MISMATCH
        )
        return Proposal(
            company=company_name,
            ats=ats,
            token=token,
            evidence=evidence,
            board_name=identity,
        )

    # No employer name available, so existence is all we can establish. Fetching the
    # board is the only way to learn even that, and a posting count at least separates
    # a live board from a parked slug.
    try:
        postings = adapter.fetch(probe_company)
    except SourceError:
        return None

    return Proposal(
        company=company_name,
        ats=ats,
        token=token,
        evidence=Evidence.BOARD_HAS_JOBS if postings else Evidence.BOARD_EXISTS,
        postings=len(postings),
        detail="no employer name published — confirm by hand before trusting",
    )


#: Legal-entity suffixes a board renders but a watchlist doesn't carry. Deliberately
#: narrower than ``_DROPPABLE``: dropping "energy" or "solutions" is right when
#: guessing a slug and wrong when comparing names, because "Hitachi Energy" and
#: "Hitachi" are different employers.
_LEGAL_SUFFIXES = (
    "inc", "llc", "ltd", "limited", "corp", "corporation", "company", "co",
    "plc", "gmbh", "ag", "as", "asa", "ab", "oy", "nv", "bv", "sa", "spa",
    "pte", "pty", "kk", "srl", "holdings", "group",
)


def names_match(configured: str, reported: str) -> bool:
    """Compare a watchlist name to the name a board reports for itself.

    Strict by design. A false positive here is the exact failure spec §13 calls out:
    a token that resolves, looks verified, and returns a different employer's jobs.
    So a one-word name must match outright — "Delta" does not get to claim "Delta Air
    Lines" — and only a multi-word name may match by prefix, where the extra words are
    almost always a descriptor rather than a different company.
    """

    def key(value: str) -> str:
        lowered = "".join(ch for ch in value.lower() if ch.isalnum() or ch.isspace())
        words = [w for w in lowered.split() if w]
        while len(words) > 1 and words[-1] in _LEGAL_SUFFIXES:
            words.pop()
        return " ".join(words)

    left, right = key(configured), key(reported)
    if not left or not right:
        return False
    if left == right:
        return True
    # Prefix matching, but only where the prefix itself is multi-word. A single word
    # is far too weak a claim on a longer name: "Delta" is not Delta Air Lines.
    if " " in left and right.startswith(f"{left} "):
        return True
    return " " in right and left.startswith(f"{right} ")


# ---- the discovery pass ----------------------------------------------------


def discover(
    http: HttpClient,
    company_name: str,
    *,
    careers_url: str | None = None,
    ats_filter: list[ATS] | None = None,
    max_candidates: int = 6,
) -> DiscoveryResult:
    """Find candidate (ats, token) pairs for one company.

    The careers page is consulted first and short-circuits the probe entirely when it
    yields anything: an employer-published link makes guessing unnecessary, and every
    probe skipped is a request nobody has to serve.
    """
    result = DiscoveryResult(company=company_name)

    if careers_url:
        try:
            page = http.get_text(careers_url)
        except FetchError as exc:
            result.errors.append(f"careers page unreadable: {exc}")
            page = ""
        if page:
            for ats, token in sniff_careers_page(page):
                result.tried += 1
                result.proposals.append(
                    Proposal(
                        company=company_name,
                        ats=ats,
                        token=token,
                        evidence=Evidence.CAREERS_PAGE,
                        detail=careers_url,
                    )
                )
            if result.proposals:
                result.proposals.sort(key=lambda p: p.rank)
                return result

    targets = ats_filter or [a for a in ATS if a is not ATS.UNKNOWN and adapter_for(a)]
    # Workday tokens carry a tenant, a data centre, and a site; there is no slug to
    # guess, so probing it would be noise. It is resolvable from a careers page only.
    targets = [a for a in targets if a is not ATS.WORKDAY]

    for token in slug_candidates(company_name, limit=max_candidates):
        for ats in targets:
            result.tried += 1
            proposal = _probe(http, company_name, ats, token)
            if proposal is None:
                continue
            if proposal.proposable:
                result.proposals.append(proposal)
            else:
                result.rejected.append(proposal)
                log.info(
                    "token belongs to another employer",
                    extra={"company": company_name, "token": token, "board": proposal.board_name},
                )

    result.proposals.sort(key=lambda p: p.rank)
    return result
