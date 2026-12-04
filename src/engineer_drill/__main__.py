from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .client import APIClient
from .config import DrillError, load_config, xdg_path
from .http_api import RunningServer
from .projects import sync_project
from .service import StudyService
from .study import Study

LOGGER = logging.getLogger("engineer_drill.server")


@contextmanager
def server_logging(level: str) -> Iterator[None]:
    logger = logging.getLogger("engineer_drill")
    handler = logging.StreamHandler(sys.stderr)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ"
    )
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    old_level, old_propagate = logger.level, logger.propagate
    logger.setLevel(level)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        handler.close()
        logger.setLevel(old_level)
        logger.propagate = old_propagate


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Practice your code and engineering knowledge in a terminal"
    )
    parser.add_argument("command", choices=("tui", "serve"), nargs="?", default="tui")
    parser.add_argument("--server", help="Connect the TUI to an existing HTTP(S) API")
    parser.add_argument("--host", default="127.0.0.1", help="API bind address (serve only)")
    parser.add_argument(
        "--port", type=int, default=8765, help="API port (serve only; default: 8765)"
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        help="Server stderr log level (serve only; default: INFO)",
    )
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="Serve beyond loopback without a token; rely on your network to restrict access",
    )
    parser.add_argument(
        "--token-env",
        default="ENGINEER_DRILL_API_TOKEN",
        help="Environment variable holding the API bearer token",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="Config file (default: $XDG_CONFIG_HOME/engineer-drill/config.toml)",
    )
    parser.add_argument(
        "--demo", action="store_true", help="Use the offline starter deck and separate demo history"
    )
    parser.add_argument("--mode", choices=("mixed", "project", "knowledge"), default="mixed")
    parser.add_argument("--topic", default="all", help="Start with one configured topic")
    parser.add_argument("--project", default="all", help="Start with one configured project name")
    parser.add_argument("--stats", action="store_true", help="Print study progress as JSON")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Check config, agent executable, and project paths without an agent call",
    )
    parser.add_argument(
        "--sync", action="store_true", help="Clone/refresh configured remote caches, then exit"
    )
    args = parser.parse_args(argv)
    study = None
    client = None
    running = None
    old_handlers = {}
    try:
        if not 0 <= args.port <= 65535:
            raise DrillError("--port must be between 0 and 65535")
        token = os.environ.get(args.token_env) or None
        if args.server:
            if args.command != "tui" or args.sync or args.demo or args.config:
                raise DrillError(
                    "--server uses the server's configuration and demo mode; omit --config, --demo, --sync, and serve"
                )
            client = APIClient(args.server, token)
            settings = client.metadata()
            _validate_filters(args, settings["topics"], settings["projects"])
            if args.doctor:
                print(json.dumps(settings, indent=2))
            elif args.stats:
                print(json.dumps(client.stats(), indent=2))
            else:
                from .app import DrillApp

                DrillApp(client, args.mode, args.topic, args.project).run()
            return
        if args.config and not args.config.exists():
            raise DrillError(f"Configuration file does not exist: {args.config}")
        config = load_config(args.config)
        if args.doctor:
            command = shutil.which(config.command[0])
            missing = [p.path for p in config.projects if p.path and not Path(p.path).is_dir()]
            report = {
                "config": str(args.config or xdg_path("config") / "config.toml"),
                "agent": command,
                "git": shutil.which("git"),
                "missing_project_paths": missing,
                "projects": [p.name for p in config.projects],
                "data_dir": str(config.data_dir),
                "note": "No authentication or live agent call was attempted.",
            }
            print(json.dumps(report, indent=2))
            sys.exit(
                0
                if (args.demo or command)
                and not missing
                and (not any(p.repo for p in config.projects) or report["git"])
                else 1
            )
        if args.sync:
            for project in config.projects:
                if project.repo:
                    sync_project(project, config.cache_dir, config.git_timeout)
                    print(f"Updated {project.name}")
            return
        study = Study(config, demo=args.demo)
        service = StudyService(study)
        _validate_filters(args, service.metadata()["topics"], service.metadata()["projects"])
        if args.stats:
            print(json.dumps(study.store.stats(), indent=2))
            return

        # Closing a terminal or stopping a user service must also stop the model
        # or Git process group owned by this session.
        def stop(_signum, _frame):
            study.runner.cancel()
            raise KeyboardInterrupt

        for sig in (signal.SIGTERM, signal.SIGHUP):
            old_handlers[sig] = signal.signal(sig, stop)
        if args.command == "serve":
            with server_logging(args.log_level):
                running = RunningServer(
                    service, args.host, args.port, token, args.allow_unauthenticated
                )
                try:
                    print(f"Engineer Drill API listening on {running.url}", flush=True)
                    LOGGER.info("server_started url=%s", running.url)
                    while running.thread.is_alive():
                        running.thread.join(0.5)
                finally:
                    LOGGER.info("server_stopping")
                    running.close()
                    running = None
                    LOGGER.info("server_stopped")
            return
        from .app import DrillApp

        DrillApp(study, args.mode, args.topic, args.project).run()
    except KeyboardInterrupt:
        pass
    except (DrillError, OSError, sqlite3.Error) as exc:
        print(f"engineer-drill: {exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        if client:
            client.close()
        if running:
            running.close()
        if study:
            study.store.close()
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)


def _validate_filters(args, topics: list[str], projects: list[str]) -> None:
    if args.topic not in ["all", *topics]:
        raise DrillError(f"Unknown topic {args.topic!r}")
    if args.project not in ["all", *projects]:
        raise DrillError(f"Unknown project {args.project!r}")


def serve_main() -> None:
    main(["serve", *sys.argv[1:]])


if __name__ == "__main__":
    main()
