from __future__ import annotations

import logging
import uvicorn

from .config import BridgeConfig
from .server import create_app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    config = BridgeConfig.from_env()
    app = create_app(config)
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        log_level="info",
        timeout_graceful_shutdown=3,
        ws_max_size=32 * 1024 * 1024,
    )


if __name__ == "__main__":
    main()
