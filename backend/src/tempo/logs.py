"""Logging setup shared by every Tempo entry point (API, worker, relay, routing-data update).

HTTP client libraries log every request line with its full URL at INFO level; a URL can carry
private data (the coordinates of a MOTIS journey search), so ``httpx2`` only reports warnings
and errors.
"""

import logging


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
