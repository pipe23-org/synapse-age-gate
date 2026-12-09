"""Configuration of the verification service, from a TOML file and environment variables."""

import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)


class ConfigError(Exception):
    """Raised when a configuration file is missing, unparseable, or invalid."""


class AppConfig(BaseModel):
    """The ``[app]`` table: application-level settings."""

    model_config = ConfigDict(extra="forbid")

    verifier_url: str
    callback_url: str
    shared_secret: str = Field(min_length=32)
    audience: str
    page_path: Path | None = None


class Config(BaseSettings):
    """The whole configuration file. Add sections as fields on this model."""

    model_config = SettingsConfigDict(
        env_prefix="SYNAPSE_AGE_GATE_",
        env_nested_delimiter="__",
        extra="forbid",
        case_sensitive=True,
    )

    app: AppConfig


def load_config(path: str | Path) -> Config:
    """Load and validate a configuration file.

    Args:
        path: Path to the TOML file.

    Returns:
        The validated configuration.

    Raises:
        ConfigError: The file is missing, not valid TOML, or fails validation.
    """
    file = Path(path)
    if not file.is_file():
        raise ConfigError(f"config file not found: {path}")

    class _Config(Config):
        """Binds the TOML source to this call's path without shared class state."""

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            """Order the sources: init, env, then this call's TOML file.

            `case_sensitive=True` on the model keeps TOML table and key names
            exact; the environment source is built case-insensitive so the
            documented upper-case variable names keep matching.
            """
            return (
                init_settings,
                EnvSettingsSource(settings_cls, case_sensitive=False),
                TomlConfigSettingsSource(settings_cls, toml_file=file),
            )

    try:
        return _Config()
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc
    except ValidationError as exc:
        raise ConfigError(f"invalid configuration in {path}: {exc}") from exc
