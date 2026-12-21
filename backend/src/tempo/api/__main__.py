"""Process entry point of the private Tempo API (``python -m tempo.api``).

The container port is published on the node (``TEMPO_API_PORT``, default 18000, host mode: the
production stack of the infrastructure repository, ``portainer/assistant/``); Home Assistant, on the
host network, calls it there and the port is not opened to the Internet. An optional Cloudflare
tunnel publishes only ``/calendar/`` (docs/home-assistant.md, "Privacy").
Authentication: one bearer token (``api.app``); the feed URL carries its own token
(``api.calendar_feed``). No access log: a feed path contains its token.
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
        access_log=False,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
