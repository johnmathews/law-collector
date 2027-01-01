"""Constanto (the law-collector project): collects law documents from official portals."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__: str = version("lawc")
except PackageNotFoundError:  # pragma: no cover - only when run from an uninstalled tree
    __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
