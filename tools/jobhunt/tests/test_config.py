from __future__ import annotations

from pathlib import Path

import pytest

from jobhunt.config import Config, ConfigError, load_config, save_companies
from jobhunt.models import ATS, Company


def test_loads_project_config(config: Config) -> None:
    assert config.profile.identity.years_experience == 8
    assert "oil & gas" in config.profile.domains
    assert config.filters.comp.target_total_comp == 220000
    assert config.filters.comp.reject_below == 190000
    assert config.filters.freshness.max_age_days == 45
    assert config.companies


def test_role_families_present(config: Config) -> None:
    keys = {family.key for family in config.roles.families}
    assert {"customer_success", "industry_solutions", "program_product"} <= keys
    deprioritized = next(f for f in config.roles.families if f.key == "deprioritized_technical")
    assert deprioritized.weight == 0.5


def test_fetchable_requires_token_and_ats(config: Config) -> None:
    for company in config.fetchable_companies():
        assert company.enabled
        assert company.token
        assert company.ats is not ATS.UNKNOWN


def test_registry_tokens_start_unverified(config: Config) -> None:
    """Guards the trust posture: a seeded token must never claim to be verified."""
    assert all(not c.token_verified for c in config.companies)


def test_company_lookup_is_case_insensitive(config: Config) -> None:
    assert config.company("cognite") is not None
    assert config.company("COGNITE") is not None
    assert config.company("Nonexistent Co") is None


def test_missing_config_dir(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="config directory not found"):
        load_config(tmp_path / "nope", tmp_path / "data")


def test_missing_file(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    with pytest.raises(ConfigError, match="missing config file"):
        load_config(tmp_path / "config", tmp_path / "data")


def test_invalid_yaml(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "profile.yaml").write_text("identity: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(cfg, tmp_path / "data")


def test_schema_violation_is_reported(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "profile.yaml").write_text(
        "identity:\n  years_experience: not-a-number\n  current_role: x\n"
        "  location: y\n  degree: z\ndomains: []\nstrengths: []\n"
        "technical_fluency: []\nanti_targets: []\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="failed validation"):
        load_config(cfg, tmp_path / "data")


def test_duplicate_companies_rejected(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir()
    for name in ("profile.yaml", "filters.yaml", "roles.yaml", "domains.yaml"):
        (cfg / name).write_text(
            (Path(__file__).parent.parent / "config" / name).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    (cfg / "companies.yaml").write_text(
        "companies:\n"
        "  - name: Cognite\n    ats: greenhouse\n    token: cognite\n"
        "  - name: cognite\n    ats: greenhouse\n    token: other\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="duplicate"):
        load_config(cfg, tmp_path / "data")


def test_save_companies_round_trips(tmp_path: Path, config: Config) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir()
    for name in ("profile.yaml", "filters.yaml", "roles.yaml", "domains.yaml"):
        (cfg / name).write_text(
            (config.config_dir / name).read_text(encoding="utf-8"), encoding="utf-8"
        )

    original = [*config.companies, Company(name="New Co", ats=ATS.LEVER, token="newco")]
    save_companies(cfg, original)
    reloaded = load_config(cfg, tmp_path / "data")

    assert len(reloaded.companies) == len(original)
    added = reloaded.company("New Co")
    assert added is not None
    assert added.ats is ATS.LEVER
    assert added.token == "newco"
    assert not added.token_verified
    assert "token_verified" in (cfg / "companies.yaml").read_text(encoding="utf-8")


def test_resume_is_optional(config: Config) -> None:
    """config/resume.md is gitignored; absence must not break loading."""
    assert config.resume is None or isinstance(config.resume, str)
