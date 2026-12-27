from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path

from citysearch.config import DEFAULT_CACHE_DIR, REPO_ROOT

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(prog="citysearch", description="CitySearch API server and utilities")
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve_parser = subparsers.add_parser("serve", help="Run the FastAPI server for San Francisco")
    serve_parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    serve_parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8000")),
        help="Bind port (default: $PORT or 8000)",
    )
    serve_parser.add_argument(
        "--cache-dir",
        type=Path,
        default=DEFAULT_CACHE_DIR,
        help="Local cache directory for OSM/Overpass data and computed layers",
    )

    export_parser = subparsers.add_parser(
        "export-openapi",
        help="Write FastAPI OpenAPI schema to api/openapi.json without loading OSM data",
    )
    export_parser.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "api" / "openapi.json",
        help="Output path for OpenAPI JSON (default: api/openapi.json)",
    )

    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.command == "serve":
        import uvicorn

        from citysearch.api import create_app

        app = create_app(cache_dir=args.cache_dir)
        uvicorn.run(app, host=args.host, port=args.port)
    elif args.command == "export-openapi":
        from citysearch.api import create_app

        app = create_app()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(app.openapi(), indent=2) + "\n", encoding="utf-8")
        logger.info("Wrote OpenAPI schema to %s", args.output)


if __name__ == "__main__":
    main()
