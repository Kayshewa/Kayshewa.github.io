"""Location classification (spec §3 filter 1, §7.1 location points).

The distinctions that matter:

* Houston metro — best case, scores highest.
* Fully remote US — acceptable.
* Remote but pinned to a timezone that excludes US Central — kept, flagged, penalized.
* Remote outside the US — rejected.
* Hybrid or on-site anywhere but Houston — rejected.

"Houston, TX (Hybrid)" passes: hybrid is only disqualifying *outside* the home metro.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from .config import LocationFilter


class LocationKind(StrEnum):
    HOUSTON = "houston"
    REMOTE_US = "remote_us"
    REMOTE_TZ_RESTRICTED = "remote_tz_restricted"
    REMOTE_NON_US = "remote_non_us"
    HYBRID_ELSEWHERE = "hybrid_elsewhere"
    ONSITE_ELSEWHERE = "onsite_elsewhere"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class LocationVerdict:
    kind: LocationKind
    detail: str
    flags: tuple[str, ...] = ()

    @property
    def acceptable(self) -> bool:
        return self.kind in {
            LocationKind.HOUSTON,
            LocationKind.REMOTE_US,
            LocationKind.REMOTE_TZ_RESTRICTED,
        }


_REMOTE = re.compile(r"\b(remote|work from home|wfh|distributed|anywhere)\b", re.IGNORECASE)
_HYBRID = re.compile(r"\b(hybrid|on[-\s]?site|onsite|in[-\s]office|in[-\s]person)\b", re.IGNORECASE)

# Timezone pins. US Central is home; anything that names a zone without including
# Central is a restriction we keep but flag.
_TIMEZONE = re.compile(
    r"\b(pacific|pst|pdt|mountain|mst|mdt|eastern|est|edt|central|cst|cdt|"
    r"gmt|utc|cet|bst|ist|aest)\b",
    re.IGNORECASE,
)

_US_MARKERS = re.compile(
    r"\b(u\.?s\.?a?\.?|united states|us[-\s]based|nationwide|domestic|"
    r"al|ak|az|ar|ca|co|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|"
    r"mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy)\b",
    re.IGNORECASE,
)

_NON_US = re.compile(
    r"\b(canada|toronto|vancouver|montreal|uk|united kingdom|london|england|scotland|"
    r"ireland|dublin|germany|berlin|munich|france|paris|netherlands|amsterdam|norway|"
    r"oslo|sweden|stockholm|denmark|copenhagen|spain|madrid|italy|milan|poland|warsaw|"
    r"india|bangalore|bengaluru|hyderabad|pune|singapore|australia|sydney|melbourne|"
    r"japan|tokyo|china|shanghai|beijing|brazil|sao paulo|mexico city|monterrey|"
    r"emea|apac|latam|europe|asia|middle east|dubai|abu dhabi|saudi|qatar)\b",
    re.IGNORECASE,
)


def classify_location(raw: str | None, rules: LocationFilter) -> LocationVerdict:
    """Map a posting's location string onto a LocationKind."""
    if not raw or not raw.strip():
        return LocationVerdict(
            LocationKind.UNKNOWN, "no location stated", ("location_unstated",)
        )

    text = raw.strip()
    lowered = text.lower()

    in_home_metro = any(alias.lower() in lowered for alias in rules.home_metro_aliases) or (
        rules.home_metro.lower() in lowered
    )
    is_remote = bool(_REMOTE.search(lowered))
    is_hybrid = bool(_HYBRID.search(lowered))
    mentions_non_us = bool(_NON_US.search(lowered))

    # Home metro wins outright — hybrid in Houston is a Houston job.
    if in_home_metro and not (is_remote and mentions_non_us):
        detail = f"{rules.home_metro} metro" + (" (hybrid)" if is_hybrid else "")
        return LocationVerdict(LocationKind.HOUSTON, detail)

    if is_remote:
        if mentions_non_us and not _US_MARKERS.search(lowered):
            return LocationVerdict(
                LocationKind.REMOTE_NON_US, f"remote outside the US: {text}"
            )

        zones = {match.group(0).lower() for match in _TIMEZONE.finditer(lowered)}
        if zones:
            home_zones = {z.lower() for z in rules.home_timezones}
            if zones & home_zones:
                return LocationVerdict(
                    LocationKind.REMOTE_US, f"remote, includes US Central: {text}"
                )
            return LocationVerdict(
                LocationKind.REMOTE_TZ_RESTRICTED,
                f"remote but pinned to {', '.join(sorted(zones))}: {text}",
                ("timezone_restricted",),
            )

        if mentions_non_us:
            return LocationVerdict(
                LocationKind.REMOTE_NON_US, f"remote outside the US: {text}"
            )
        return LocationVerdict(LocationKind.REMOTE_US, f"remote (US): {text}")

    if mentions_non_us:
        return LocationVerdict(LocationKind.ONSITE_ELSEWHERE, f"on-site abroad: {text}")

    if is_hybrid:
        return LocationVerdict(
            LocationKind.HYBRID_ELSEWHERE, f"hybrid outside {rules.home_metro}: {text}"
        )

    return LocationVerdict(
        LocationKind.ONSITE_ELSEWHERE, f"on-site outside {rules.home_metro}: {text}"
    )
