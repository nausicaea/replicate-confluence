"""Replicate a Confluence Data Center 10.2 instance from production to a test instance."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("replicate-confluence")
except PackageNotFoundError:  # pragma: no cover - only when the package is not installed
    __version__ = "0.0.0"
