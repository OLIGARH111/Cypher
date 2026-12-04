"""Entry point: `python -m jarvis_backend --port 8765` or the packaged jarvis-backend.exe sidecar.

The desktop shell passes the session token through the JARVIS_TOKEN environment variable
(never on the command line, where other processes could read it) and its own PID via
--parent-pid so the backend exits if the shell disappears without a clean shutdown.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import os
import secrets
import sys
from pathlib import Path

import psutil
import uvicorn

from . import __version__
from .api import create_app
from .paths import default_data_dir, ensure_dir, migrate_old_data


def _setup_logging(data_dir: Path, verbose: bool) -> None:
    logs = ensure_dir(data_dir / "logs")
    handler = logging.handlers.RotatingFileHandler(logs / "backend.log", maxBytes=2_000_000, backupCount=3,
                                                   encoding="utf-8")
    handlers: list[logging.Handler] = [handler]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def _watch_parent(pid: int, server: uvicorn.Server) -> None:
    while not server.should_exit:
        if not psutil.pid_exists(pid):
            logging.getLogger("jarvis").info("parent process %s is gone, shutting down", pid)
            server.should_exit = True
            return
        await asyncio.sleep(2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jarvis-backend", description="JARVIS backend")
    parser.add_argument("--port", type=int, default=int(os.environ.get("JARVIS_PORT", "8765")))
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--parent-pid", type=int, default=None)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    os.environ["JARVIS_PARENT_PID"] = str(args.parent_pid or os.getppid())
    data_dir = ensure_dir(args.data_dir or default_data_dir())
    migrated = migrate_old_data(data_dir)
    _setup_logging(data_dir, args.verbose)
    if migrated:
        logging.getLogger("jarvis").info("Data copied from %s", migrated)
    token = os.environ.get("JARVIS_TOKEN")
    if not token:
        token = secrets.token_urlsafe(32)
        print(f"JARVIS_TOKEN not set; generated development token: {token}", flush=True)

    server: uvicorn.Server | None = None

    def request_shutdown() -> None:
        if server is not None:
            server.should_exit = True

    app = create_app(data_dir, token, on_shutdown=request_shutdown)
    config = uvicorn.Config(app, host="127.0.0.1", port=args.port, log_config=None, access_log=False,
                            ws_max_size=16 * 1_048_576)  # 1.0.9: photos are sent over the socket
    server = uvicorn.Server(config)

    async def run() -> None:
        tasks = [asyncio.create_task(server.serve())]
        if args.parent_pid:
            tasks.append(asyncio.create_task(_watch_parent(args.parent_pid, server)))
        await tasks[0]
        for task in tasks[1:]:
            task.cancel()

    logging.getLogger("jarvis").info("JARVIS backend %s on 127.0.0.1:%s, data in %s", __version__, args.port, data_dir)
    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
