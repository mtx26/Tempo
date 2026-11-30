"""Process entry point of the private Tempo API (``python -m tempo.api``).

The container port is published on the node (``TEMPO_API_PORT``, default 18000, host mode:
``deploy/stack.yml``); Home Assistant, on the host network, calls it there and the port is not
opened to the Internet. An optional Cloudflare tunnel publishes only ``/calendar/`` (README.md).
``server_header=False``; forwarded headers are not trusted (``proxy_headers=False``), so every
request through the tunnel has the same client address: the feed has its own limiter of failed
attempts (``api.calendar_feed``). Authentication: bearer token with rotation and a limiter of
failed attempts (``api.auth``).
"""

import uvicorn

from tempo.api.app import create_app
from tempo.config import Settings

PORT = 8000


def main() -> None:  # pragma: no cover - process entry point
    from tempo.logs import configure_logging

    configure_logging()
    uvicorn.run(
        create_app(Settings()),  # values come from env / Docker secrets
        host="0.0.0.0",  # noqa: S104 - container port, published on the node
        port=PORT,
        server_header=False,
        proxy_headers=False,
        access_log=False,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
