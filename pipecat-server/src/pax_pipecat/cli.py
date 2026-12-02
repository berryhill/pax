"""CLI entrypoint for pax-pipecat-server."""

from __future__ import annotations

import logging
import os

import uvicorn

from pax_pipecat.config import ServerConfig
from pax_pipecat.server import create_app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    config = ServerConfig.from_env()
    os.environ.setdefault("PIPECAT_SCTP_MAX_CHUNK_SIZE", str(config.sctp_max_chunk_size))
    app = create_app(config)
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        log_level="info",
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
