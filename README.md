# nano-mcp

A read-only [Model Context Protocol](https://modelcontextprotocol.io) server for the nano node. It lets an MCP client such as Claude Code or Claude Desktop inspect a node over its JSON RPC: diagnose sync problems, look up accounts and blocks, and read peer, election and stats data. When it runs on the same machine as the node, it can also read the node's log files.

It runs as a separate process next to the [nano node](https://github.com/nanocurrency/nano-node) and needs no changes to the node itself.

## Read-only guarantee

The server can't send funds, open or modify wallets, generate keys or work, or change node state. Every RPC goes through an allowlist in `nano_mcp/rpc.py`, which excludes:

- every action the node gates behind `enable_control` (see `create_rpc_control_impls` in [`nano/rpc/rpc_dispatcher.cpp`](https://github.com/nanocurrency/nano-node/blob/develop/nano/rpc/rpc_dispatcher.cpp) in the node repository)
- wallet and signing actions, actions that create or expand private keys (such as `key_create`, `key_expand` and `deterministic_key`), and actions that generate work. Actions that only read public data, such as `account_key` and `work_validate`, are allowed.
- actions that mutate state even though they aren't control-gated, such as `process`, `republish`, `block_confirm`, `bootstrap`, `bootstrap_any`, `bootstrap_lazy` and `keepalive`
- `stats` with `type=objects`, which the node also treats as control-only

Run the node with `enable_control = false` as well, so you have a second layer of protection.

## Tools

| Tool | Purpose |
|---|---|
| `node_status` | Version, block counts, uptime, peer count, elections, bootstrap |
| `diagnose_sync` | Compares the local ledger with peer telemetry, then reports lag, unchecked backlog, peer shortage, missing quorum weight and election saturation |
| `account_summary` | Balance, receivable, representative and weight (confirmed and unconfirmed) |
| `account_history` | Paged block history of an account |
| `block_info` | Block contents and confirmation status |
| `receivable` | Unreceived incoming sends, largest first |
| `representatives_online` | Voting representatives with their share of online stake |
| `peers` | Connected peers |
| `telemetry` | Local telemetry, or per-peer telemetry |
| `confirmation_quorum` | Online, trended and peered weight against the quorum |
| `active_elections` | Election counts by bucket, utilisation and ages |
| `node_stats` | Stats counters, samples or database stats, with a substring filter |
| `nano_reference` | What the node's figures mean (ledger counts, quorum, elections, bootstrap, telemetry), checked against the node source |
| `convert_units` | Exact XNO ↔ raw conversion, done locally |
| `validate_account` | Address format and checksum check, done locally |
| `rpc_call` | Any other read-only RPC action on the allowlist |
| `log_files` | Node runs that have log files, with the version and network each run reported |
| `log_search` | Log entries filtered by text or regex, level, logger type and time, or the tail of the log |
| `log_summary` | Counts by level and type for a run, and its warnings and errors grouped by message with variable parts masked |

The server adds an exact `<field>_xno` value next to every raw amount it returns (and a `<field>_xno` map next to maps of raw amounts, such as `delegators`), so the model never has to do 128-bit arithmetic. It also explains figures whose meaning isn't in their names: block counts get an `uncemented` count, `confirmation_quorum` says which weight set `quorum_delta` and what weight makes a representative principal, and election ages get `_seconds` fields. It validates account addresses and block hashes before they reach the node, and `rpc_call` caps `count` at 500 for actions that list entries.

## Install

The server is published on PyPI as `nano-mcp`. The simplest way to run it is with [uv](https://docs.astral.sh/uv/), which fetches the package and a suitable Python on first use:

```sh
uvx nano-mcp
```

To pin a release, use `uvx nano-mcp@0.1.0`. To put a `nano-mcp` command on your PATH instead, run `uv tool install nano-mcp` or `python -m pip install nano-mcp` (Python 3.10+). To try unreleased code, run `uvx --from git+https://github.com/nanocurrency/nano-node-mcp.git nano-mcp`.

## Configure

| Environment variable | Default | Meaning |
|---|---|---|
| `NANO_RPC_URL` | `http://[::1]:7076` | Node RPC endpoint. The node binds RPC to IPv6 loopback by default, so `127.0.0.1` only works if `rpc.address` is changed |
| `NANO_RPC_HEADERS` | none | JSON object of extra HTTP headers, for example an API key for a hosted RPC |
| `NANO_RPC_TIMEOUT` | `15` | Request timeout in seconds |
| `NANO_LOG_DIR` | `<data path>/log` | The node's log directory. The default is the live network's default data path (`%LOCALAPPDATA%\Nano` on Windows, `~/Library/Nano` on macOS, `~/Nano` elsewhere), and it respects `NANO_APP_PATH`. Set it for a beta or test node, or a node started with `--data_path` |

The node RPC must be enabled (`rpc.enable = true` in `config-node.toml`).

### Logs

The log tools are only available when the log directory exists at startup. Otherwise the server logs a warning and serves the RPC tools alone. They only read files named like the node's log files (`log_<start time>[.<n>].log`) in that directory. The node writes them when `log.file.enable` is true, which is the default.

Timestamps in the node's logs are local time, so `since` and `until` are too. The node flushes entries below `log.flush_level` (`error` by default) in batches, so the newest info entries can lag slightly behind.

Logs contain peer addresses, the node ID and file paths. Everything a tool returns goes to the MCP client and the model behind it.

### Claude Code

```sh
claude mcp add nano --env NANO_RPC_URL=http://[::1]:7076 -- uvx nano-mcp
```

### Claude Desktop and other stdio clients

```json
{
  "mcpServers": {
    "nano": {
      "command": "uvx",
      "args": ["nano-mcp"],
      "env": { "NANO_RPC_URL": "http://[::1]:7076" }
    }
  }
}
```

If the client can't find `uvx`, give its full path as `command` (`which uvx`, or `where uvx` on Windows).

### Streamable HTTP

```sh
uvx nano-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

The server is then available at `http://127.0.0.1:8000/mcp`. It has no authentication, so keep it on loopback or put it behind an authenticating proxy.

## Development

```sh
git clone https://github.com/nanocurrency/nano-node-mcp.git
cd nano-node-mcp
python -m pip install -e ".[test]"
python -m pytest -p anyio tests
```

The tests use an in-process MCP client and a mocked RPC transport, so they don't need a running node.
