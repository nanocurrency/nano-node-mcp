import json

import httpx
import pytest
from mcp import Client

from nano_mcp import reference
from nano_mcp.rpc import READ_ONLY_ACTIONS, NodeRpc, RpcError
from nano_mcp.server import create_server

GENESIS_ACCOUNT = "nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"
XNO = 10**30


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeNode:
    """Canned RPC responses keyed by action, recording every request the server sends."""

    def __init__(self, responses):
        self.responses = responses
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        response = self.responses.get(body["action"], {"error": "Unknown command"})
        return httpx.Response(200, json=response(body) if callable(response) else response)


HEALTHY = {
    "version": {"node_vendor": "Nano V28.0", "protocol_version": "21"},
    "block_count": {"count": "1000000", "unchecked": "5", "cemented": "999990"},
    "uptime": {"seconds": "3600"},
    "peers": {"peers": {f"[::ffff:10.0.0.{i}]:7075": "21" for i in range(20)}},
    "election_statistics": {"total": "10", "aec_utilization_percentage": "2.00"},
    "bootstrap_status": {"priorities": "0", "blocking": "0"},
    "confirmation_quorum": {
        "quorum_delta": str(40_200_000 * XNO),
        "online_weight_quorum_percent": "67",
        "online_weight_minimum": str(60_000_000 * XNO),
        "online_stake_total": str(60_000_000 * XNO),
        "trended_stake_total": str(60_000_000 * XNO),
        "peers_stake_total": str(55_000_000 * XNO),
    },
    "telemetry": {"metrics": [{"block_count": "1000000", "cemented_count": "999990"}, {"block_count": "1000010", "cemented_count": "1000000"}]},
}


def make_client(responses, **kwargs):
    node = FakeNode(responses)
    rpc = NodeRpc("http://node.test", transport=httpx.MockTransport(node.handler))
    return node, Client(create_server(rpc), **kwargs)


@pytest.mark.anyio
async def test_all_tools_are_read_only():
    _, client = make_client({})
    async with client:
        tools = (await client.list_tools()).tools
    assert len(tools) == 16
    for tool in tools:
        assert tool.annotations.read_only_hint is True, tool.name
        assert tool.annotations.destructive_hint is False, tool.name


@pytest.mark.anyio
async def test_diagnose_sync_healthy():
    node, client = make_client(HEALTHY)
    async with client:
        result = await client.call_tool("diagnose_sync")
    assert not result.is_error
    data = result.structured_content
    assert data["findings"] == ["No problems detected."]
    assert data["network"]["block_lag_vs_median"] == 5
    assert data["quorum"]["quorum_delta_xno"] == "40200000"
    assert {"action": "telemetry", "raw": "true"} in node.requests


@pytest.mark.anyio
async def test_diagnose_sync_behind_and_isolated():
    responses = dict(HEALTHY)
    responses["block_count"] = {"count": "500000", "unchecked": "200000", "cemented": "400000"}
    responses["peers"] = {"peers": ""}
    responses["confirmation_quorum"] = {**HEALTHY["confirmation_quorum"], "peers_stake_total": "0"}
    _, client = make_client(responses)
    async with client:
        findings = (await client.call_tool("diagnose_sync")).structured_content["findings"]
    assert len(findings) == 5
    assert any("blocks behind" in f and "bootstrap has no accounts queued" in f and "adding few blocks" in f for f in findings)
    assert any("confirmation is lagging" in f for f in findings)
    assert any("Only 0 peers" in f for f in findings)
    assert any("no more weight than quorum_delta" in f and "can stall" in f for f in findings)
    assert any("near the default limit of 65536" in f for f in findings)


@pytest.mark.anyio
async def test_account_summary_canonicalises_and_annotates():
    responses = {"account_info": {"balance": str(3 * XNO // 2), "weight": "0", "receivable": "1"}}
    node, client = make_client(responses)
    async with client:
        result = await client.call_tool("account_summary", {"account": "xrb_" + GENESIS_ACCOUNT[5:]})
    assert result.structured_content["balance_xno"] == "1.5"
    assert result.structured_content["receivable_xno"] == "0.000000000000000000000000000001"
    assert node.requests[0]["account"] == GENESIS_ACCOUNT
    assert node.requests[0]["include_confirmed"] == "true"


@pytest.mark.anyio
async def test_invalid_account_never_reaches_node():
    node, client = make_client({})
    async with client:
        result = await client.call_tool("account_summary", {"account": GENESIS_ACCOUNT[:-1] + "4"})
    assert result.is_error
    assert "checksum" in result.content[0].text
    assert node.requests == []


@pytest.mark.anyio
async def test_rpc_call_rejects_control_and_wallet_actions():
    node, client = make_client({})
    async with client:
        for action in ["send", "stop", "wallet_export", "key_create", "process", "block_confirm", "bootstrap_priorities"]:
            result = await client.call_tool("rpc_call", {"action": action, "params": {}})
            assert result.is_error, action
            assert "allowlist" in result.content[0].text
        result = await client.call_tool("rpc_call", {"action": "stats", "params": {"type": "objects"}})
        assert result.is_error
    assert node.requests == []


@pytest.mark.anyio
async def test_rpc_call_forwards_allowed_action():
    node, client = make_client({"delegators_count": {"count": "42"}})
    async with client:
        result = await client.call_tool("rpc_call", {"action": "delegators_count", "params": {"account": GENESIS_ACCOUNT, "action": "send"}})
    assert result.structured_content == {"count": "42"}
    assert node.requests == [{"action": "delegators_count", "account": GENESIS_ACCOUNT}]


@pytest.mark.anyio
async def test_node_error_is_reported():
    _, client = make_client({"block_info": {"error": "Block not found"}})
    async with client:
        result = await client.call_tool("block_info", {"hash": "A" * 64})
    assert result.is_error
    assert "Block not found" in result.content[0].text


@pytest.mark.anyio
async def test_representatives_online_sorted_with_share():
    responses = {
        "representatives_online": {"representatives": {"nano_a": {"weight": str(10 * XNO)}, "nano_b": {"weight": str(30 * XNO)}}},
        "confirmation_quorum": {"online_stake_total": str(40 * XNO)},
    }
    _, client = make_client(responses)
    async with client:
        data = (await client.call_tool("representatives_online", {"top": 5})).structured_content
    assert [r["account"] for r in data["representatives"]] == ["nano_b", "nano_a"]
    assert data["representatives"][0]["online_share_percent"] == 75.0
    assert data["representatives"][0]["weight_xno"] == "30"


@pytest.mark.anyio
async def test_convert_units_is_local():
    node, client = make_client({})
    async with client:
        data = (await client.call_tool("convert_units", {"amount": "0.1", "unit": "xno"})).structured_content
        bad = await client.call_tool("convert_units", {"amount": "1e-31", "unit": "xno"})
    assert data == {"raw": str(XNO // 10), "xno": "0.1"}
    assert bad.is_error
    assert node.requests == []


def test_allowlist_excludes_everything_control_gated():
    # Mirrors create_rpc_control_impls in the node's nano/rpc/rpc_dispatcher.cpp plus wallet/key/mutating actions
    forbidden = {
        "account_create", "account_move", "account_remove", "account_representative_set", "accounts_create",
        "block_create", "block_confirm", "bootstrap", "bootstrap_any", "bootstrap_lazy", "bootstrap_reset",
        "bootstrap_priorities", "database_txn_tracker", "deterministic_key", "epoch_upgrade", "keepalive",
        "key_create", "key_expand", "ledger", "node_id", "node_id_delete", "password_change", "password_enter",
        "populate_backlog", "process", "receive", "receive_minimum_set", "republish", "search_receivable",
        "search_receivable_all", "send", "sign", "stats_clear", "stop", "unchecked_clear", "unopened",
        "wallet_create", "wallet_destroy", "wallet_export", "wallet_seed", "wallet_unlock", "work_generate",
    }  # fmt: skip
    assert not forbidden & READ_ONLY_ACTIONS
    assert not any(a.startswith(("wallet_", "work_peer", "password")) for a in READ_ONLY_ACTIONS)


@pytest.mark.anyio
async def test_rpc_call_caps_count():
    node, client = make_client({"unchecked": {"blocks": ""}, "frontiers": {"frontiers": ""}, "version": {}})
    async with client:
        await client.call_tool("rpc_call", {"action": "unchecked", "params": {}})
        await client.call_tool("rpc_call", {"action": "frontiers", "params": {"account": GENESIS_ACCOUNT, "count": 4294967295}})
        await client.call_tool("rpc_call", {"action": "version", "params": {}})
        bad = await client.call_tool("rpc_call", {"action": "chain", "params": {"block": "A" * 64, "count": "lots"}})
    assert bad.is_error
    assert node.requests == [
        {"action": "unchecked", "count": "500"},
        {"action": "frontiers", "account": GENESIS_ACCOUNT, "count": "500"},
        {"action": "version"},
    ]


@pytest.mark.anyio
async def test_rpc_call_forwards_params_named_like_python_arguments():
    node, client = make_client({"version": {}})
    async with client:
        result = await client.call_tool("rpc_call", {"action": "version", "params": {"self": 1, "params": 2}})
    assert not result.is_error
    assert node.requests == [{"action": "version", "self": "1", "params": "2"}]


@pytest.mark.anyio
async def test_action_cannot_be_overridden_by_params():
    node = FakeNode({})
    rpc = NodeRpc("http://node.test", transport=httpx.MockTransport(node.handler))
    with pytest.raises(RpcError, match="first argument"):
        await rpc.call("version", action="send")
    assert node.requests == []


@pytest.mark.anyio
async def test_empty_lists_and_maps_keep_their_shape():
    responses = {
        "stats": {"type": "counters", "entries": ""},
        "telemetry": {"metrics": ""},
        "receivable": {"blocks": ""},
        "representatives_online": {"representatives": ""},
        "peers": {"peers": ""},
    }
    _, client = make_client(responses)
    async with client:
        stats = (await client.call_tool("node_stats")).structured_content
        telemetry = (await client.call_tool("telemetry", {"per_peer": True})).structured_content
        receivable = (await client.call_tool("receivable", {"account": GENESIS_ACCOUNT})).structured_content
        hashes = (await client.call_tool("rpc_call", {"action": "receivable", "params": {"account": GENESIS_ACCOUNT}})).structured_content
        reps = (await client.call_tool("rpc_call", {"action": "representatives_online", "params": {}})).structured_content
        weights = (await client.call_tool("rpc_call", {"action": "representatives_online", "params": {"weight": "true"}})).structured_content
        peers = (await client.call_tool("peers")).structured_content
    assert (stats["entries"], stats["truncated"]) == ([], False)
    assert telemetry["metrics"] == []
    # The node lists bare hashes unless asked for amounts or sources, which it gives by hash
    assert receivable["blocks"] == {}
    assert hashes["blocks"] == []
    assert reps["representatives"] == []
    assert weights["representatives"] == {}
    assert peers == {"count": 0, "peers": {}}


@pytest.mark.anyio
async def test_diagnose_sync_behind_while_bootstrap_works():
    responses = dict(HEALTHY)
    responses["block_count"] = {"count": "500000", "unchecked": "5", "cemented": "499990"}
    responses["bootstrap_status"] = {"priorities": "1200", "blocking": "30"}
    _, client = make_client(responses)
    async with client:
        findings = (await client.call_tool("diagnose_sync")).structured_content["findings"]
    assert any("working through 1200 accounts, and 30 more wait" in f for f in findings)
    # Only 10 blocks wait to be cemented, so the cemented lag is the missing blocks, not slow confirmation
    assert not any("confirmation is lagging" in f for f in findings)


@pytest.mark.anyio
async def test_election_ages_also_in_seconds():
    responses = {**HEALTHY, "election_statistics": {"total": "1", "max_election_age": "13512", "average_election_age": "250"}}
    _, client = make_client(responses)
    async with client:
        elections = (await client.call_tool("node_status")).structured_content["elections"]
    assert (elections["max_election_age_seconds"], elections["average_election_age_seconds"]) == (13.512, 0.25)


@pytest.mark.anyio
async def test_node_stats_filter_matches_sample_names():
    samples = {
        "type": "samples",
        "entries": [
            {"time": "10:00:00", "sample": "active_election_duration", "min": "0", "max": "60000", "values": ["250"]},
            {"time": "10:00:00", "sample": "bootstrap_tag_duration", "min": "0", "max": "30000", "values": ["40"]},
        ],
    }
    _, client = make_client({"stats": samples})
    async with client:
        entries = (await client.call_tool("node_stats", {"type": "samples", "filter": "ELECTION"})).structured_content["entries"]
    assert [e["sample"] for e in entries] == ["active_election_duration"]


@pytest.mark.anyio
async def test_account_history_rejects_head_of_another_account():
    other = "nano_1111111111111111111111111111111111111111111111111111hifc8npp"
    responses = {"account_history": {"account": other, "history": ""}}
    _, client = make_client(responses)
    async with client:
        result = await client.call_tool("account_history", {"account": GENESIS_ACCOUNT, "head": "A" * 64})
    assert result.is_error
    assert f"is a block of {other}, not of {GENESIS_ACCOUNT}" in result.content[0].text


@pytest.mark.anyio
async def test_nano_reference_lists_and_returns_topics():
    node, client = make_client({})
    async with client:
        listing = (await client.call_tool("nano_reference")).structured_content
        quorum = (await client.call_tool("nano_reference", {"topic": " Quorum "})).structured_content
        unknown = await client.call_tool("nano_reference", {"topic": "consensus"})
    assert set(listing["topics"]) == set(reference.TOPICS)
    assert quorum["topic"] == "quorum"
    assert "quorum_delta" in quorum["text"]
    assert quorum["sources"]
    assert unknown.is_error
    assert "ledger_counts" in unknown.content[0].text
    assert node.requests == []


def test_every_reference_topic_names_its_sources():
    for name, entry in reference.TOPICS.items():
        assert entry["summary"] and entry["text"] and entry["sources"], name


@pytest.mark.anyio
async def test_confirmation_quorum_names_its_basis_and_principal_minimum():
    responses = {
        "confirmation_quorum": {
            **HEALTHY["confirmation_quorum"],
            "quorum_delta": str(70_000_000 * XNO * 67 // 100),
            "online_stake_total": str(70_000_000 * XNO),
            "trended_stake_total": str(65_000_000 * XNO),
        }
    }
    _, client = make_client(responses)
    async with client:
        online = (await client.call_tool("confirmation_quorum")).structured_content
        responses["confirmation_quorum"] = HEALTHY["confirmation_quorum"]
        floor = (await client.call_tool("confirmation_quorum")).structured_content
    assert online["quorum_delta_basis"] == "online_stake_total"
    assert online["principal_rep_minimum_xno"] == "65000"
    # Trended weight is never reported below the minimum, and a tie means the minimum set it
    assert floor["quorum_delta_basis"] == "online_weight_minimum"


@pytest.mark.anyio
async def test_node_status_gives_uncemented_count():
    _, client = make_client(HEALTHY)
    async with client:
        data = (await client.call_tool("node_status")).structured_content
    assert data["block_count"]["uncemented"] == "10"


@pytest.mark.anyio
async def test_diagnose_sync_reports_many_unchecked_below_the_limit():
    responses = dict(HEALTHY)
    responses["block_count"] = {**HEALTHY["block_count"], "unchecked": "20000"}
    _, client = make_client(responses)
    async with client:
        findings = (await client.call_tool("diagnose_sync")).structured_content["findings"]
    assert findings == ["20000 unchecked blocks are waiting on blocks they depend on."]


@pytest.mark.anyio
async def test_peer_telemetry_is_marked_self_reported():
    _, client = make_client(HEALTHY)
    async with client:
        peers = (await client.call_tool("telemetry", {"per_peer": True})).structured_content
    assert "about itself" in peers["note"]


@pytest.mark.anyio
async def test_diagnose_sync_flags_peered_weight_equal_to_quorum_delta():
    responses = dict(HEALTHY)
    quorum = HEALTHY["confirmation_quorum"]
    responses["confirmation_quorum"] = {**quorum, "peers_stake_total": quorum["quorum_delta"]}
    _, client = make_client(responses)
    async with client:
        findings = (await client.call_tool("diagnose_sync")).structured_content["findings"]
    assert len(findings) == 1
    assert "no more weight than quorum_delta" in findings[0]


@pytest.mark.anyio
async def test_uncemented_never_goes_negative():
    responses = dict(HEALTHY)
    # The node reads count before cemented, so blocks cemented in between can put cemented ahead
    responses["block_count"] = {"count": "1000000", "unchecked": "0", "cemented": "1000002"}
    _, client = make_client(responses)
    async with client:
        data = (await client.call_tool("node_status")).structured_content
    assert data["block_count"]["uncemented"] == "0"


@pytest.mark.anyio
async def test_quorum_delta_basis_follows_the_weight_that_gives_quorum_delta():
    # Online weight moved after the node computed quorum_delta from trended weight
    responses = {
        "confirmation_quorum": {
            **HEALTHY["confirmation_quorum"],
            "quorum_delta": str(65_000_000 * XNO * 67 // 100),
            "online_stake_total": str(66_000_000 * XNO),
            "trended_stake_total": str(65_000_000 * XNO),
        }
    }
    _, client = make_client(responses)
    async with client:
        result = (await client.call_tool("confirmation_quorum")).structured_content
    assert result["quorum_delta_basis"] == "trended_stake_total"
