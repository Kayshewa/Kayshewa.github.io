"""Configuration loading.

Everything tunable lives in ``config/*.yaml`` — nothing about the candidate or the
thresholds is hardcoded here (spec §2, §3). Files are parsed into Pydantic models so a
typo in YAML fails at load with a pointed message instead of at scoring time.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .models import Company

CONFIG_DIR_ENV = "JOBHUNT_CONFIG_DIR"
DATA_DIR_ENV = "JOBHUNT_DATA_DIR"
SITE_DIR_ENV = "JOBHUNT_SITE_DIR"

ModelT = TypeVar("ModelT", bound=BaseModel)


class ConfigError(RuntimeError):
    """Raised when configuration is missing or malformed."""


class Identity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    years_experience: int
    current_role: str
    location: str
    degree: str


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identity: Identity
    domains: list[str]
    strengths: list[str]
    technical_fluency: list[str]
    anti_targets: list[str]


class CompFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_total_comp: int
    reject_below: int
    currency: str = "USD"


class FreshnessFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_age_days: int


class LocationFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    home_metro: str
    home_metro_aliases: list[str] = Field(default_factory=list)
    remote_ok: bool = True
    remote_country: str = "US"
    home_timezones: list[str] = Field(default_factory=list)
    reject_hybrid_outside_home_metro: bool = True


class SeniorityFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accept: list[str]
    reject: list[str]
    reject_overrides: list[str] = Field(default_factory=list)


class Filters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comp: CompFilter
    freshness: FreshnessFilter
    location: LocationFilter
    seniority: SeniorityFilter


class RoleFamily(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    weight: float = Field(ge=0.0, le=1.0)
    priority: int
    title_patterns: list[str]


class Roles(BaseModel):
    model_config = ConfigDict(extra="forbid")

    families: list[RoleFamily]
    dev_heavy_signals: list[str] = Field(default_factory=list)
    clearance_signals: list[str] = Field(default_factory=list)


class DomainKeywords(BaseModel):
    """One vertical's keyword set.

    ``strong`` terms are conclusive on their own; ``weak`` terms only count when a
    posting hits more than one, which keeps "energy" from matching every SaaS role.
    """

    model_config = ConfigDict(extra="forbid")

    key: str
    label: str
    strong: list[str] = Field(default_factory=list)
    weak: list[str] = Field(default_factory=list)


class SignalSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strong: list[str] = Field(default_factory=list)
    weak: list[str] = Field(default_factory=list)


class Domains(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domains: list[DomainKeywords]
    dev_heavy_signals: SignalSet = SignalSet()
    travel_heavy_signals: list[str] = Field(default_factory=list)
    clearance_signals: list[str] = Field(default_factory=list)


class CompanyRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    companies: list[Company]


class Config(BaseModel):
    """Everything loaded from disk, plus the paths it came from."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    profile: Profile
    filters: Filters
    roles: Roles
    domains: Domains
    companies: list[Company]
    resume: str | None = None
    config_dir: Path
    data_dir: Path

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobhunt.db"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir.parent / ".cache"

    @property
    def digest_dir(self) -> Path:
        return self.data_dir.parent / "digests"

    @property
    def site_dir(self) -> Path:
        """Where ``jobhunt publish`` writes, inside the public GitHub Pages site.

        Derived from the repository rather than from ``data_dir``: this is a property
        of where the site lives, not of where run state happens to be pointed. Two
        levels above the tool is the repository root, so digests are served from
        ``/jobhunt/`` and the existing landing page is untouched.
        """
        return default_site_dir()

    def company(self, name: str) -> Company | None:
        """Case-insensitive lookup by display name."""
        needle = name.strip().lower()
        for company in self.companies:
            if company.name.lower() == needle:
                return company
        return None

    def fetchable_companies(self) -> list[Company]:
        return [c for c in self.companies if c.fetchable]


def project_root() -> Path:
    """The directory containing ``config/`` — the installed package's parent."""
    return Path(__file__).resolve().parent.parent


def default_config_dir() -> Path:
    override = os.environ.get(CONFIG_DIR_ENV)
    return Path(override).expanduser() if override else project_root() / "config"


def default_data_dir() -> Path:
    override = os.environ.get(DATA_DIR_ENV)
    return Path(override).expanduser() if override else project_root() / "data"


def default_site_dir() -> Path:
    """``<repo>/jobhunt`` — the published-digest directory in the Pages site."""
    override = os.environ.get(SITE_DIR_ENV)
    return Path(override).expanduser() if override else project_root().parent.parent / "jobhunt"


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"missing config file: {path}")
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name} is not valid YAML: {exc}") from exc
    if loaded is None:
        raise ConfigError(f"{path.name} is empty")
    if not isinstance(loaded, dict):
        raise ConfigError(f"{path.name} must be a mapping at the top level")
    return loaded


def _parse(model: type[ModelT], data: dict[str, Any], path: Path) -> ModelT:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{path.name} failed validation:\n{exc}") from exc


def load_config(
    config_dir: Path | None = None,
    data_dir: Path | None = None,
) -> Config:
    """Load and validate every config file. Raises ``ConfigError`` on any problem."""
    cfg_dir = (config_dir or default_config_dir()).expanduser()
    dat_dir = (data_dir or default_data_dir()).expanduser()

    if not cfg_dir.is_dir():
        raise ConfigError(
            f"config directory not found: {cfg_dir}\n"
            f"Set {CONFIG_DIR_ENV} or run from the project root."
        )

    profile = _parse(Profile, _read_yaml(cfg_dir / "profile.yaml"), cfg_dir / "profile.yaml")
    filters = _parse(Filters, _read_yaml(cfg_dir / "filters.yaml"), cfg_dir / "filters.yaml")
    roles = _parse(Roles, _read_yaml(cfg_dir / "roles.yaml"), cfg_dir / "roles.yaml")
    domains = _parse(Domains, _read_yaml(cfg_dir / "domains.yaml"), cfg_dir / "domains.yaml")
    registry = _parse(
        CompanyRegistry, _read_yaml(cfg_dir / "companies.yaml"), cfg_dir / "companies.yaml"
    )

    if not roles.families:
        raise ConfigError("roles.yaml defines no families")

    duplicates = _duplicate_names([c.name for c in registry.companies])
    if duplicates:
        raise ConfigError(f"companies.yaml has duplicate entries: {', '.join(duplicates)}")

    # Resume is optional and personal — read as free text, never committed (§12).
    resume_path = cfg_dir / "resume.md"
    resume = resume_path.read_text(encoding="utf-8") if resume_path.exists() else None

    return Config(
        profile=profile,
        filters=filters,
        roles=roles,
        domains=domains,
        companies=registry.companies,
        resume=resume,
        config_dir=cfg_dir,
        data_dir=dat_dir,
    )


def _duplicate_names(names: list[str]) -> list[str]:
    seen: set[str] = set()
    dupes: list[str] = []
    for name in names:
        key = name.lower()
        if key in seen and name not in dupes:
            dupes.append(name)
        seen.add(key)
    return dupes


def save_companies(config_dir: Path, companies: list[Company]) -> None:
    """Rewrite ``companies.yaml`` from the registry.

    Comments in the file are lost — that is why the CLI, not a human, is the intended
    caller (spec §6). The trust header is re-emitted so the warning survives a rewrite.
    """
    header = (
        "# Company registry (spec §6). Rewritten by `jobhunt companies`/`sources check`.\n"
        "#\n"
        "# token_verified: false means nobody has confirmed this ATS token belongs to this\n"
        "# employer. A wrong token returns another company's jobs and silently poisons the\n"
        "# digest. Run `jobhunt sources check --record` to verify board identity.\n\n"
    )
    payload = {
        "companies": [
            company.model_dump(mode="json", exclude_defaults=False) for company in companies
        ]
    }
    target = config_dir / "companies.yaml"
    target.write_text(
        header + yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, width=100),
        encoding="utf-8",
    )
