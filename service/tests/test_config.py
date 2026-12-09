from pathlib import Path

import pytest

from synapse_age_gate_service.config import ConfigError, load_config
from tests.conftest import VERIFIER_URL, render_config

PREFIX = "SYNAPSE_AGE_GATE_"


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body)
    return path


def test_toml_load(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path, render_config(audience="https://from-toml.example")))
    assert config.app.audience == "https://from-toml.example"


def test_env_overrides_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"{PREFIX}APP__AUDIENCE", "https://from-env.example")
    config = load_config(_write(tmp_path, render_config(audience="https://from-toml.example")))
    assert config.app.audience == "https://from-env.example"


def test_unknown_toml_key_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="invalid configuration"):
        load_config(_write(tmp_path, render_config(bogus="1")))


def test_unknown_prefixed_env_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"{PREFIX}APP__BOGUS", "1")
    with pytest.raises(ConfigError, match="invalid configuration"):
        load_config(_write(tmp_path, render_config()))


def test_unknown_top_level_prefixed_env_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pins the coupling CONFIG_ENV_VAR relies on: the file locator shares the
    # value-override prefix and must be ignored by the loader.
    monkeypatch.setenv(f"{PREFIX}TOTALLY_BOGUS", "1")
    config = load_config(_write(tmp_path, render_config()))
    assert config.app.verifier_url == VERIFIER_URL


def test_capitalised_toml_table_rejected(tmp_path: Path) -> None:
    body = render_config().replace("[app]", "[App]")
    with pytest.raises(ConfigError, match="invalid configuration"):
        load_config(_write(tmp_path, body))


def test_capitalised_toml_key_rejected(tmp_path: Path) -> None:
    body = render_config().replace("audience", "Audience")
    with pytest.raises(ConfigError, match="invalid configuration"):
        load_config(_write(tmp_path, body))


def test_short_shared_secret_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="shared_secret"):
        load_config(_write(tmp_path, render_config(shared_secret="s" * 31)))


def test_shared_secret_of_32_characters_accepted(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path, render_config(shared_secret="s" * 32)))
    assert config.app.shared_secret == "s" * 32


def test_invalid_toml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(_write(tmp_path, "this is = = not toml"))


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")


def test_missing_app_table_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="invalid configuration"):
        load_config(_write(tmp_path, ""))


def test_page_path_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(f"{PREFIX}APP__PAGE_PATH", "/srv/page.html")
    config = load_config(_write(tmp_path, render_config()))
    assert config.app.page_path == Path("/srv/page.html")
