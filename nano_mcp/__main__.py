import argparse
import logging

from nano_mcp.logs import LogReader, default_log_dir
from nano_mcp.rpc import NodeRpc
from nano_mcp.server import create_server


def main() -> None:
    parser = argparse.ArgumentParser(prog="nano-mcp", description="Read-only MCP server for a nano node")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="bind address for streamable-http")
    parser.add_argument("--port", type=int, default=8000, help="port for streamable-http")
    args = parser.parse_args()

    # httpx logs every request at INFO, which drowns out anything useful in the client's server log
    logging.getLogger("httpx").setLevel(logging.WARNING)
    log_dir = default_log_dir()
    if log_dir.is_dir():
        logs = LogReader(log_dir)
    else:
        logs = None
        logging.getLogger("nano_mcp").warning("Log tools disabled: %s does not exist. Set NANO_LOG_DIR to the node's log directory.", log_dir)
    server = create_server(NodeRpc.from_env(), logs)
    if args.transport == "stdio":
        server.run("stdio")
    else:
        server.run("streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
