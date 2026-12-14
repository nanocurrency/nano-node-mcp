"""Minimal async client for the node JSON RPC, restricted to read-only actions."""

import json
import os
from typing import Any

import httpx

# Actions that only read state. Everything gated by enable_control in the node's nano/rpc/rpc_dispatcher.cpp,
# every wallet/key action and every action that changes node or ledger state is deliberately absent.
READ_ONLY_ACTIONS = frozenset(
    {
        "account_balance",
        "account_block_count",
        "account_get",
        "account_history",
        "account_info",
        "account_key",
        "account_representative",
        "account_weight",
        "accounts_balances",
        "accounts_frontiers",
        "accounts_receivable",
        "accounts_representatives",
        "active_difficulty",
        "available_supply",
        "block_account",
        "block_count",
        "block_info",
        "blocks",
        "blocks_info",
        "bootstrap_status",
        "chain",
        "confirmation_active",
        "confirmation_history",
        "confirmation_info",
        "confirmation_quorum",
        "delegators",
        "delegators_count",
        "election_statistics",
        "frontier_count",
        "frontiers",
        "nano_to_raw",
        "peers",
        "pruned_exists",
        "raw_to_nano",
        "receivable",
        "receivable_exists",
        "representatives",
        "representatives_online",
        "stats",
        "successors",
        "telemetry",
        "unchecked",
        "unchecked_get",
        "unchecked_keys",
        "uptime",
        "validate_account_number",
        "version",
        "work_validate",
    }
)

# stats type=objects is control gated by the node, so keep the read-only surface identical
READ_ONLY_STATS_TYPES = frozenset({"counters", "samples", "database"})


def _flag(params: dict[str, Any], name: str) -> bool:
    return str(params.get(name, "")).lower() in ("true", "1")


def _receivable_shape(params: dict[str, Any]) -> type:
    # The node lists bare hashes unless a threshold, source, min_version or sorting asks for amounts by hash
    detailed = str(params.get("threshold", "0")) not in ("", "0") or any(_flag(params, f) for f in ("source", "min_version", "sorting"))
    return dict if detailed else list


# Fields holding a list or a map, which boost property_tree writes as "" when they are empty, so that callers
# get [] or {} instead. Each shape is from the action's handler in the node's nano/node/json_handler.cpp.
CONTAINER_FIELDS: dict[str, dict[str, Any]] = {
    "account_history": {"history": list},
    "accounts_receivable": {"blocks": dict},
    "blocks": {"blocks": dict},
    "blocks_info": {"blocks": dict, "blocks_not_found": list},
    "chain": {"blocks": list},
    "confirmation_active": {"confirmations": list},
    "confirmation_history": {"confirmations": list},
    "confirmation_info": {"blocks": dict},
    "confirmation_quorum": {"peers": list},
    "delegators": {"delegators": dict},
    "frontiers": {"frontiers": dict},
    "peers": {"peers": dict},
    "receivable": {"blocks": _receivable_shape},
    "representatives": {"representatives": dict},
    "representatives_online": {"representatives": lambda params: dict if _flag(params, "weight") else list},
    "stats": {"entries": list},
    "successors": {"blocks": list},
    "telemetry": {"metrics": list},
    "unchecked": {"blocks": dict},
    "unchecked_keys": {"unchecked": list},
}


class RpcError(Exception):
    pass


class NodeRpc:
    def __init__(self, url: str, headers: dict[str, str] | None = None, timeout: float = 15.0, transport: httpx.AsyncBaseTransport | None = None):
        self.url = url
        self._client = httpx.AsyncClient(headers=headers, timeout=timeout, transport=transport)

    @classmethod
    def from_env(cls) -> "NodeRpc":
        url = os.environ.get("NANO_RPC_URL", "http://[::1]:7076")
        headers = json.loads(os.environ["NANO_RPC_HEADERS"]) if os.environ.get("NANO_RPC_HEADERS") else None
        timeout = float(os.environ.get("NANO_RPC_TIMEOUT", "15"))
        return cls(url, headers=headers, timeout=timeout)

    async def call(self, action: str, /, **params: Any) -> dict[str, Any]:
        if "action" in params:
            raise RpcError("pass the action as the first argument, not in params")
        if action not in READ_ONLY_ACTIONS:
            raise RpcError(f"action '{action}' is not in the read-only allowlist")
        if action == "stats" and params.get("type") not in READ_ONLY_STATS_TYPES:
            raise RpcError(f"stats type must be one of {sorted(READ_ONLY_STATS_TYPES)}")
        # The node parses every value through boost property_tree, so send scalars as strings
        body = {"action": action, **{k: _stringify(v) for k, v in params.items() if v is not None}}
        try:
            response = await self._client.post(self.url, json=body)
        except httpx.HTTPError as e:
            raise RpcError(f"cannot reach node RPC at {self.url}: {e}") from e
        if response.status_code != 200:
            raise RpcError(f"node RPC returned HTTP {response.status_code}: {response.text[:200]}")
        try:
            result = response.json()
        except ValueError as e:
            raise RpcError(f"node RPC returned invalid JSON: {response.text[:200]}") from e
        if isinstance(result, dict) and "error" in result:
            raise RpcError(f"{action}: {result['error']}")
        if isinstance(result, dict):
            for field, shape in CONTAINER_FIELDS.get(action, {}).items():
                if result.get(field) == "":
                    result[field] = (shape if isinstance(shape, type) else shape(params))()
        return result

    async def aclose(self) -> None:
        await self._client.aclose()


def _stringify(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return [_stringify(v) for v in value]
    return value
