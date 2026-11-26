"""Entry point:  python -m svcr [-c config.json] [--port 8100]"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys

import uvicorn

from .api import create_app
from .engine import Engine
from .events import HubLogHandler


def main() -> None:
    ap = argparse.ArgumentParser(prog="svcr", description="multichannel DeckLink recorder")
    ap.add_argument("-c", "--config", default="config.json")
    ap.add_argument("--base-dir", default=None, help="dir for state/schedule/log (default: config dir)")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    config_path = os.path.abspath(args.config)
    base_dir = os.path.abspath(args.base_dir or os.path.dirname(config_path))
    os.makedirs(os.path.join(base_dir, "log"), exist_ok=True)

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger("svcr")
    root.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    fh = logging.handlers.RotatingFileHandler(os.path.join(base_dir, "log", "svcr.log"),
                                              maxBytes=10_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)

    engine = Engine(config_path, base_dir)
    root.addHandler(HubLogHandler(engine.hub))
    srv = engine.config.section("server")
    host, port = args.host or srv["host"], args.port or srv["port"]

    engine.start()
    app = create_app(engine)
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False,
                            timeout_graceful_shutdown=2)
    server = uvicorn.Server(config)
    root.info("SVCR listening on http://%s:%d", host, port)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        engine.shutdown()
        root.info("bye")


if __name__ == "__main__":
    main()
