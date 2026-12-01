"""Logging setup shared by every entry point: no secret-bearing URL in the logs."""

import logging
import subprocess
import sys

PROCESS = (
    "import logging; from tempo.logs import configure_logging; configure_logging(); "
    "print(logging.getLogger('tempo').getEffectiveLevel(), "
    "logging.getLogger('httpx2').getEffectiveLevel())"
)


def test_http_client_request_lines_are_silenced() -> None:
    """In a fresh process, like each entry point: Tempo at INFO, httpx2 at WARNING."""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", PROCESS], capture_output=True, text=True, check=True
    )
    assert result.stdout.split() == [str(logging.INFO), str(logging.WARNING)]


def test_version_comes_from_the_package_metadata() -> None:
    from importlib.metadata import version

    import tempo

    assert tempo.__version__ == version("tempo-backend") != "0.0.0"
