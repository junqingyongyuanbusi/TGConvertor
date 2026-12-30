"""Headless entry point bundled as the macOS desktop login sidecar (PyInstaller)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .web_server import create_server


def main() -> None:
    parser = argparse.ArgumentParser(prog="tgconvertor-login-server")
    parser.add_argument("--static-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()

    server = create_server(
        host=args.host,
        port=args.port,
        static_dir=args.static_dir,
        output_dir=args.output_dir,
        env_file=args.env_file,
    )
    actual_host, actual_port = server.server_address[:2]
    print(
        json.dumps({"host": actual_host, "port": actual_port}),
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
