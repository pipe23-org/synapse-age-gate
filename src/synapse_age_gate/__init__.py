"""Top-level package for synapse-age-gate."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("synapse-age-gate")
except PackageNotFoundError:  # pragma: no cover - not installed (editable source tree)
    __version__ = "0.0.0"
