from __future__ import annotations

import uvicorn

from services.storage_governance import configure_runtime_logging

from .config import load_config
from .server import create_app


def main() -> None:
    configure_runtime_logging("lanzou_monitor")
    config = load_config()
    uvicorn.run(create_app(config), host=config.host, port=config.port, log_config=None, access_log=False)


if __name__ == "__main__":
    main()
