"""HTTP client with the fetch etiquette from spec §5.4.

Non-negotiables implemented here: an identifying User-Agent, one request per second per
domain, exponential backoff on 429/5xx, hard timeouts, and a 6-hour on-disk cache so
development re-runs don't hammer anyone's careers API.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .logging import get_logger

log = get_logger("http")

USER_AGENT = (
    "jobhunt/0.1 (personal job-search tool; +https://kayshewa.github.io; "
    "contact: tripiandkayshewa@gmail.com)"
)

CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = 30.0
MIN_INTERVAL_PER_HOST = 1.0
MAX_RETRIES = 3
CACHE_TTL_SECONDS = 6 * 60 * 60
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})

#: Cap on an HTML page read via ``get_text``. Careers pages are the only HTML this
#: tool reads, and the ATS links it looks for are in the markup, not the prose.
MAX_TEXT_BYTES = 2_000_000


class FetchError(RuntimeError):
    """A fetch that exhausted retries or returned an unusable response."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(slots=True)
class FetchResult:
    url: str
    status: int
    json_body: Any
    from_cache: bool


class HttpClient:
    """Rate-limited, cached JSON fetcher.

    Not thread-safe by design — the run loop is sequential per host, and the global
    concurrency cap in the spec is satisfied by fetching one company at a time.
    """

    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        cache_ttl: int = CACHE_TTL_SECONDS,
        use_cache: bool = True,
        min_interval: float = MIN_INTERVAL_PER_HOST,
        client: httpx.Client | None = None,
    ) -> None:
        self.cache_dir = cache_dir
        self.cache_ttl = cache_ttl
        self.use_cache = use_cache and cache_dir is not None
        self.min_interval = min_interval
        self._last_request: dict[str, float] = {}
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
        )
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    # ---- cache -----------------------------------------------------------

    def _cache_path(self, method: str, url: str, body: str) -> Path | None:
        if self.cache_dir is None:
            return None
        digest = hashlib.sha256(f"{method} {url} {body}".encode()).hexdigest()[:32]
        return self.cache_dir / f"{digest}.json"

    def _read_cache(self, path: Path | None) -> Any | None:
        if path is None or not self.use_cache or not path.exists():
            return None
        age = time.time() - path.stat().st_mtime
        if age > self.cache_ttl:
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.debug("cache read failed", extra={"path": str(path), "error": str(exc)})
            return None

    def _write_cache(self, path: Path | None, payload: Any) -> None:
        if path is None or not self.use_cache:
            return
        try:
            path.write_text(json.dumps(payload), encoding="utf-8")
        except (OSError, TypeError) as exc:
            log.debug("cache write failed", extra={"path": str(path), "error": str(exc)})

    # ---- rate limiting ---------------------------------------------------

    def _throttle(self, url: str) -> None:
        host = urlparse(url).netloc
        last = self._last_request.get(host)
        if last is not None:
            wait = self.min_interval - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_request[host] = time.monotonic()

    # ---- fetching --------------------------------------------------------

    def get_json(self, url: str, *, params: dict[str, str] | None = None) -> FetchResult:
        return self._request("GET", url, params=params)

    def post_json(self, url: str, *, body: dict[str, Any]) -> FetchResult:
        return self._request("POST", url, body=body)

    def get_text(self, url: str, *, max_bytes: int = MAX_TEXT_BYTES) -> str:
        """Fetch a page as text, for reading an employer's careers page (spec §5).

        Separate from ``_request`` because that one insists on JSON — correct for every
        ATS API, wrong for HTML. Truncates rather than streaming an unbounded page into
        memory: the ATS links we're looking for sit in the markup near the top, and a
        careers page heavy enough to blow past the cap is one whose useful content is
        rendered client-side anyway, where no amount of reading would find them.
        """
        cache_path = self._cache_path("GET-TEXT", url, "")
        cached = self._read_cache(cache_path)
        if isinstance(cached, str):
            log.debug("cache hit", extra={"url": url})
            return cached

        last_error = "no attempt made"
        for attempt in range(1, MAX_RETRIES + 1):
            self._throttle(url)
            try:
                response = self._client.get(url, follow_redirects=True)
            except httpx.TimeoutException as exc:
                last_error = f"timeout: {exc}"
            except httpx.HTTPError as exc:
                last_error = f"transport error: {exc}"
            else:
                if response.status_code in RETRY_STATUS:
                    last_error = f"HTTP {response.status_code}"
                elif response.is_error:
                    raise FetchError(
                        f"{url}: HTTP {response.status_code}", status=response.status_code
                    )
                else:
                    text = response.text[:max_bytes]
                    self._write_cache(cache_path, text)
                    return text

            log.warning(
                "fetch failed, backing off",
                extra={"url": url, "attempt": attempt, "error": last_error},
            )
            if attempt < MAX_RETRIES:
                time.sleep(2.0 ** (attempt - 1))

        raise FetchError(f"{url}: {last_error} after {MAX_RETRIES} attempts")

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> FetchResult:
        body_key = json.dumps(body, sort_keys=True) if body else ""
        full_url = url if not params else f"{url}?{httpx.QueryParams(params)}"
        cache_path = self._cache_path(method, full_url, body_key)

        cached = self._read_cache(cache_path)
        if cached is not None:
            log.debug("cache hit", extra={"url": full_url})
            return FetchResult(url=full_url, status=200, json_body=cached, from_cache=True)

        last_error: str = "no attempt made"
        for attempt in range(1, MAX_RETRIES + 1):
            self._throttle(url)
            try:
                response = self._client.request(method, url, params=params, json=body)
            except httpx.TimeoutException as exc:
                last_error = f"timeout: {exc}"
            except httpx.HTTPError as exc:
                last_error = f"transport error: {exc}"
            else:
                if response.status_code in RETRY_STATUS:
                    last_error = f"HTTP {response.status_code}"
                    if attempt == MAX_RETRIES:
                        raise FetchError(
                            f"{full_url}: {last_error} after {attempt} attempts",
                            status=response.status_code,
                        )
                elif response.is_error:
                    raise FetchError(
                        f"{full_url}: HTTP {response.status_code}", status=response.status_code
                    )
                else:
                    try:
                        payload = response.json()
                    except ValueError as exc:
                        raise FetchError(f"{full_url}: response was not JSON ({exc})") from exc
                    self._write_cache(cache_path, payload)
                    return FetchResult(
                        url=full_url,
                        status=response.status_code,
                        json_body=payload,
                        from_cache=False,
                    )

            backoff = 2.0 ** (attempt - 1)
            log.warning(
                "fetch failed, backing off",
                extra={"url": full_url, "attempt": attempt, "error": last_error},
            )
            if attempt < MAX_RETRIES:
                time.sleep(backoff)

        raise FetchError(f"{full_url}: {last_error} after {MAX_RETRIES} attempts")

    def url_resolves(self, url: str) -> bool:
        """Liveness check for a posting link (spec §6 freshness / §8 closure detection)."""
        self._throttle(url)
        try:
            response = self._client.head(url)
            if response.status_code == 405:
                response = self._client.get(url)
        except httpx.HTTPError as exc:
            log.debug("liveness check failed", extra={"url": url, "error": str(exc)})
            return False
        return response.status_code < 400
