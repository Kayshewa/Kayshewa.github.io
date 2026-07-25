from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from jobhunt.http import USER_AGENT, FetchError, HttpClient

URL = "https://boards-api.greenhouse.io/v1/boards/examplecorp/jobs"


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    """Backoff is real in production and instant in tests."""
    monkeypatch.setattr("jobhunt.http.time.sleep", lambda _: None)


@respx.mock
def test_get_json_returns_payload(http: HttpClient) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, json={"jobs": []}))
    result = http.get_json(URL)
    assert result.json_body == {"jobs": []}
    assert result.status == 200
    assert not result.from_cache
    assert route.call_count == 1


@respx.mock
def test_sends_identifying_user_agent(http: HttpClient) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, json={}))
    http.get_json(URL)
    assert route.calls[0].request.headers["user-agent"] == USER_AGENT
    assert "contact:" in USER_AGENT


@respx.mock
def test_retries_then_succeeds(http: HttpClient) -> None:
    route = respx.get(URL).mock(
        side_effect=[
            httpx.Response(503),
            httpx.Response(500),
            httpx.Response(200, json={"jobs": [1]}),
        ]
    )
    assert http.get_json(URL).json_body == {"jobs": [1]}
    assert route.call_count == 3


@respx.mock
def test_gives_up_after_max_retries(http: HttpClient) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(429))
    with pytest.raises(FetchError) as excinfo:
        http.get_json(URL)
    assert excinfo.value.status == 429
    assert route.call_count == 3


@respx.mock
def test_404_is_not_retried(http: HttpClient) -> None:
    """A wrong token 404s. Hammering it three times helps nobody."""
    route = respx.get(URL).mock(return_value=httpx.Response(404))
    with pytest.raises(FetchError) as excinfo:
        http.get_json(URL)
    assert excinfo.value.status == 404
    assert route.call_count == 1


@respx.mock
def test_non_json_response_raises(http: HttpClient) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, text="<html>nope</html>"))
    with pytest.raises(FetchError, match="not JSON"):
        http.get_json(URL)


@respx.mock
def test_timeout_is_retried_then_raises(http: HttpClient) -> None:
    route = respx.get(URL).mock(side_effect=httpx.ConnectTimeout("too slow"))
    with pytest.raises(FetchError, match="timeout"):
        http.get_json(URL)
    assert route.call_count == 3


@respx.mock
def test_cache_prevents_second_request(tmp_path: Path) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, json={"jobs": ["a"]}))
    client = HttpClient(cache_dir=tmp_path / ".cache", use_cache=True, min_interval=0.0)
    try:
        first = client.get_json(URL)
        second = client.get_json(URL)
    finally:
        client.close()

    assert route.call_count == 1
    assert not first.from_cache
    assert second.from_cache
    assert second.json_body == {"jobs": ["a"]}


@respx.mock
def test_expired_cache_refetches(tmp_path: Path) -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, json={"jobs": []}))
    client = HttpClient(cache_dir=tmp_path / ".cache", use_cache=True, cache_ttl=0, min_interval=0.0)
    try:
        client.get_json(URL)
        client.get_json(URL)
    finally:
        client.close()
    assert route.call_count == 2


@respx.mock
def test_query_params_are_part_of_the_cache_key(tmp_path: Path) -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json={"jobs": []}))
    client = HttpClient(cache_dir=tmp_path / ".cache", use_cache=True, min_interval=0.0)
    try:
        client.get_json(URL, params={"content": "true"})
        client.get_json(URL, params={"content": "false"})
    finally:
        client.close()
    assert respx.calls.call_count == 2


@respx.mock
def test_throttle_waits_between_same_host_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []
    monkeypatch.setattr("jobhunt.http.time.sleep", lambda seconds: slept.append(seconds))
    respx.get(URL).mock(return_value=httpx.Response(200, json={}))

    client = HttpClient(cache_dir=None, use_cache=False, min_interval=1.0)
    try:
        client.get_json(URL)
        client.get_json(URL)
    finally:
        client.close()

    assert slept, "second request to the same host must be throttled"
    assert slept[0] <= 1.0


@respx.mock
def test_url_resolves(http: HttpClient) -> None:
    respx.head("https://example.com/live").mock(return_value=httpx.Response(200))
    respx.head("https://example.com/gone").mock(return_value=httpx.Response(404))
    assert http.url_resolves("https://example.com/live")
    assert not http.url_resolves("https://example.com/gone")


@respx.mock
def test_url_resolves_falls_back_to_get_on_405(http: HttpClient) -> None:
    respx.head("https://example.com/nohead").mock(return_value=httpx.Response(405))
    respx.get("https://example.com/nohead").mock(return_value=httpx.Response(200))
    assert http.url_resolves("https://example.com/nohead")


@respx.mock
def test_url_resolves_false_on_transport_error(http: HttpClient) -> None:
    respx.head("https://example.com/dead").mock(side_effect=httpx.ConnectError("no route"))
    assert not http.url_resolves("https://example.com/dead")


@respx.mock
def test_corrupt_cache_file_is_ignored(tmp_path: Path) -> None:
    cache_dir = tmp_path / ".cache"
    cache_dir.mkdir()
    route = respx.get(URL).mock(return_value=httpx.Response(200, json={"jobs": []}))
    client = HttpClient(cache_dir=cache_dir, use_cache=True, min_interval=0.0)
    try:
        client.get_json(URL)
        cached: list[Any] = list(cache_dir.glob("*.json"))
        assert cached
        cached[0].write_text("{not json", encoding="utf-8")
        result = client.get_json(URL)
    finally:
        client.close()
    assert route.call_count == 2
    assert not result.from_cache
