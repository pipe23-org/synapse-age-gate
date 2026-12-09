"""Command-line entry point for synapse-age-gate's verification service."""

import argparse
import os
import sys
from pathlib import Path

from granian import Granian
from granian.constants import Interfaces

from synapse_age_gate_service.app import CONFIG_ENV_VAR
from synapse_age_gate_service.config import ConfigError, load_config

APP_TARGET = "synapse_age_gate_service.app:app_factory"


def _serve(host: str, port: int) -> None:
    """Boot the ASGI app under granian in factory mode.

    Kept separate from ``main`` so tests can call ``main`` without starting a server.
    """
    Granian(APP_TARGET, address=host, port=port, interface=Interfaces.ASGI, factory=True).serve()


def main(argv: list[str] | None = None) -> None:
    """Validate the configuration, then serve the verification service.

    Args:
        argv: Command-line arguments; defaults to ``sys.argv`` when ``None``.
    """
    parser = argparse.ArgumentParser(
        description="Verification service that serves the age-proof page for synapse-age-gate "
        "and hands the result to the Synapse module",
    )
    parser.add_argument("--config", required=True, help="Path to the TOML configuration file.")
    parser.add_argument("--host", default="127.0.0.1", help="Address to bind (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8000, help="Port to bind (default: 8000).")
    args = parser.parse_args(argv)

    try:
        load_config(args.config)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc

    os.environ[CONFIG_ENV_VAR] = str(Path(args.config).resolve())
    _serve(args.host, args.port)


if __name__ == "__main__":
    main()
