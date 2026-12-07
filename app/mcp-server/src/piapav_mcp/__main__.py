"""Command line entry point; configuration errors never print credentials."""

import argparse
import logging

import uvicorn

from piapav_mcp.config import load_settings
from piapav_mcp.server import create_http_app, create_server


def main() -> None:
    parser = argparse.ArgumentParser(description="PiaPav MCP adapter")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", help="HTTP listen host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, help="HTTP listen port (default: 8001)")
    args = parser.parse_args()
    try:
        settings = load_settings(args.transport, host=args.host, port=args.port)
    except ValueError:
        parser.exit(2, "Invalid adapter configuration. Check PIAPAV_* settings; credentials are not displayed.\n")
    # Keep SDK and HTTP diagnostics off stdout, which belongs to the stdio protocol.
    logging.basicConfig(level=logging.INFO)
    server = create_server(settings)
    if settings.transport == "stdio":
        server.run(transport="stdio")
    else:
        uvicorn.run(create_http_app(server, settings), host=settings.host, port=settings.port, access_log=False)


if __name__ == "__main__":
    main()
