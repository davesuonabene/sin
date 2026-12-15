"""pytest entry point: isolate GAIA before any test module imports gaia."""

from tests import gaia_test_isolation  # noqa: F401

