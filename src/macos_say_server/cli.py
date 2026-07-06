import argparse
from pathlib import Path

import uvicorn

from .server import app, configure_cache


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the macOS say HTTP server.")
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind to")
    parser.add_argument("--port", type=int, default=2576, help="Port to listen on")
    parser.add_argument("--cache-dir", type=Path, default=Path(".cache/audio"), help="Directory for cached AIFF files")
    parser.add_argument("--cache-ttl-seconds", type=int, default=86400, help="Cache TTL in seconds; 0 disables reuse")
    parser.add_argument(
        "--cache-cleanup-interval-seconds",
        type=int,
        default=300,
        help="Minimum seconds between lazy cleanup passes",
    )
    parser.add_argument("--cache-max-files", type=int, default=0, help="Maximum cached files; 0 means unlimited")
    parser.add_argument("--cache-max-bytes", type=int, default=0, help="Maximum cached bytes; 0 means unlimited")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    configure_cache(
        cache_dir=args.cache_dir,
        ttl_seconds=args.cache_ttl_seconds,
        cleanup_interval_seconds=args.cache_cleanup_interval_seconds,
        max_files=args.cache_max_files,
        max_bytes=args.cache_max_bytes,
    )
    uvicorn.run(app, host=args.host, port=args.port)
    return 0
