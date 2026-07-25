"""Shared fixtures. Nothing here touches the network — respx intercepts every call."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from jobhunt.config import Config, load_config
from jobhunt.http import HttpClient
from jobhunt.models import ATS, Category, Company

FIXTURE_DIR = Path(__file__).parent / "fixtures"
PROJECT_CONFIG_DIR = Path(__file__).parent.parent / "config"


def fixture(name: str) -> Any:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture
def example_company() -> Company:
    return Company(
        name="Example Corp",
        ats=ATS.GREENHOUSE,
        token="examplecorp",
        category=Category.AI_SAAS,
        domain_relevance=1.0,
        enabled=True,
        token_verified=True,
    )


@pytest.fixture
def unverified_company(example_company: Company) -> Company:
    return example_company.model_copy(update={"token_verified": False})


@pytest.fixture
def http(tmp_path: Path) -> Iterator[HttpClient]:
    """A client with rate limiting and caching off so tests stay fast and hermetic."""
    client = HttpClient(cache_dir=tmp_path / ".cache", use_cache=False, min_interval=0.0)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def config(tmp_path: Path) -> Config:
    """The project's real config, with data written to a temp dir."""
    return load_config(PROJECT_CONFIG_DIR, tmp_path / "data")
