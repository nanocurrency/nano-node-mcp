"""What the node's numbers mean, for the model to look up instead of guessing.

Every statement here was checked against the node source (V29 development branch), listed in each topic's sources.
A topic is for what the RPC fields don't say themselves. When the node changes, check the sources again.
"""

TOPICS: dict[str, dict[str, object]] = {
    "ledger_counts": {
        "summary": "block_count fields: count, cemented, unchecked, and what a gap between them means",
        "sources": ["nano/node/json_handler.cpp (block_count)", "nano/node/unchecked_map.cpp", "nano/node/nodeconfig.hpp"],
        "text": """\
- count: blocks in this node's ledger, confirmed or not. On a pruned node it includes pruned blocks, and 'full' and
  'pruned' are given as well.
- cemented: blocks this node has confirmed. count - cemented (the 'uncemented' field) is blocks it has but has not
  confirmed yet. A small gap is normal. A gap that keeps growing means confirmation is not keeping up.
- A count close to cemented says nothing about whether the node has every block on the network. Compare count with
  peers' telemetry (diagnose_sync) for that.
- unchecked: blocks that arrived before a block they depend on (their previous block, or the send they receive). They
  wait in memory, not in the database, so a restart empties them. The map holds at most max_unchecked_blocks
  (config-node.toml, 65536 by default) and drops the oldest past that, so a count at that limit means blocks are being
  dropped and will have to be fetched again.""",
    },
    "quorum": {
        "summary": "online, trended and minimum weight, quorum_delta, principal representatives and peers_stake_total",
        "sources": [
            "nano/node/online_reps.cpp",
            "nano/node/json_handler.cpp (confirmation_quorum)",
            "nano/node/repcrawler.cpp (total_weight)",
            "nano/node/node.cpp (vote observers)",
            "nano/node/vote_router.cpp, nano/node/vote_rebroadcaster.cpp, nano/node/vote_solicitor.cpp",
            "nano/node/wallet.hpp, nano/node/wallet.cpp (have_half_rep, check_rep_impl)",
            "nano/node/monitor.cpp",
            "nano/node/election.cpp (confirm_if_quorum), nano/secure/election_ballot.cpp (evaluate)",
            "nano/secure/network_params.hpp, nano/secure/network_params.cpp, nano/lib/constants.hpp",
        ],
        "text": """\
- online_stake_total: the ledger weight of every principal representative this node has recently seen a vote from
  that reached an election (or came too late for one), or a reply to its rep crawler. A representative stops counting
  10 to 15 minutes after its last such vote: the cutoff is 10 minutes (twice the longest an election runs), but the
  node only trims the list when it takes a trended weight sample.
- trended_stake_total: the median of online weight samples taken every 5 minutes and kept for 2 weeks on the live
  network. A sample is skipped while online weight is below online_weight_minimum. It is never reported below
  online_weight_minimum.
- online_weight_minimum: a floor from config-node.toml, 60 million XNO by default, so a node with few peers cannot
  set its quorum too low.
- quorum_delta: online_weight_quorum_percent (67) percent of the largest of online, trended and minimum weight.
  quorum_delta_basis says which of the three set it. An election confirms a block once the weight voting for it
  leads any competing fork by quorum_delta, and the weight of final votes for it reaches quorum_delta.
- Principal representative: one with more than 0.1% of the trended weight (principal_rep_minimum). Only their votes
  reach elections.
- peers_stake_total: the weight of representatives this node is directly connected to, found by its rep crawler.
  The node asks only the principal ones among them for votes. At or below quorum_delta it keeps reaching out for more
  peers, and below it, it logs that it may not be able to confirm transactions. Peers rebroadcast votes for blocks they
  are electing, and final votes for blocks they confirmed recently, but a peer whose wallets hold a representative with
  at least half the principal minimum rebroadcasts none, unless it runs as a super rebroadcaster. So rebroadcast votes
  can confirm blocks the network is voting on now, but
  blocks the node is catching up on, which the network confirmed long ago, need votes it asks for directly and can
  stall.""",
    },
    "elections": {
        "summary": "the active elections container, election kinds, limits, ages and utilisation",
        "sources": [
            "nano/node/json_handler.cpp (election_statistics, confirmation_active)",
            "nano/node/active_elections.hpp",
            "nano/node/scheduler/priority.hpp, priority.cpp, hinted.hpp, hinted.cpp, optimistic.cpp",
            "nano/node/node.cpp (start_election), nano/node/wallet.cpp",
            "nano/secure/network_params.hpp",
        ],
        "text": """\
- Elections run in the active elections container (AEC), 5000 slots by default (active_elections.size).
  aec_utilization_percentage is total / size. Near 100%, new elections wait for slots.
- priority: the normal path. Blocks wait in buckets by account balance, and each bucket gets reserved election slots
  (100 by default, up to 150 while the AEC has room), so low balance spam cannot crowd out other accounts.
- hinted: started for a block the node is not electing yet but which has already received votes worth at least 10% of
  trended weight. While the block's dependencies are not cemented, and its final votes are below quorum, the elections
  start on those dependencies instead. It catches the node up with what the network is confirming. At most 20% of the
  AEC.
- optimistic: started on the head block of an account whose confirmed height lags its head by more than 16 blocks,
  or that has nothing confirmed yet, to confirm the whole run at once. At most 10% of the AEC.
- manual: started by the block_confirm RPC, or by the node's wallets for unconfirmed sends to their accounts.
- A priority or manual election ends unconfirmed after 5 minutes, a hinted or optimistic one after 30 seconds.
- max_election_age and average_election_age are in milliseconds (the server adds _seconds fields). Ages near those
  limits mean elections are not reaching quorum.
- confirmation_active 'unconfirmed' counts active elections not yet confirmed; 'confirmed' counts those confirmed but
  not yet cleared from the container.""",
    },
    "bootstrap": {
        "summary": "what bootstrap_status priorities and blocking mean",
        "sources": [
            "nano/node/json_handler.cpp (bootstrap_status)",
            "nano/node/bootstrap/bootstrap_service.cpp",
            "nano/node/bootstrap/account_sets_index.hpp, account_sets_index.cpp",
            "nano/node/bootstrap/bootstrap_context.cpp (inspect), nano/node/bootstrap/account_feedback.cpp",
            "nano/node/bootstrap/bootstrap_config.hpp",
            "nano/node/bootstrap/frontier_strategy.cpp",
            "nano/node/bootstrap/topo_strategy.hpp, topo_strategy.cpp",
        ],
        "text": """\
- The node bootstraps continuously, with several strategies running at once. The priorities strategy pulls the
  blocks of accounts it thinks are behind; the frontier scan compares peers' account frontiers with the ledger and
  queues accounts that are behind; the topology scan, on by default, fetches blocks from peers that serve a topology
  index. Every block a strategy fetches feeds both counts: once added, it queues its account, and a send also queues
  its destination; once it is found to miss the send it receives, its account goes to blocking.
- priorities: accounts queued to be pulled, each with a priority. An account leaves when pulls for it keep coming back
  empty. Capped at 256 * 1024, dropping the lowest.
- blocking: accounts whose next block could not be added because a block it depends on (usually the send it
  receives) is missing. The bootstrapper looks for the account that holds the dependency and fetches it. An account
  leaves this set when one of its blocks is added, when the send it waits for is added, or after 15 minutes
  (blocking_decay). Capped at 256 * 1024, dropping the oldest.
- Both near zero while the ledger is far behind its peers means bootstrap is adding few blocks, since every block it
  adds queues accounts. Check whether the block count rises over a few minutes; if it does not, bootstrap is not
  finding the missing blocks. Large and steady counts while the gap keeps closing are normal during a sync.""",
    },
    "telemetry": {
        "summary": "what peer telemetry is and how far to trust it",
        "sources": ["nano/node/json_handler.cpp (telemetry)", "nano/node/telemetry.hpp, telemetry.cpp", "nano/messages/telemetry.cpp"],
        "text": """\
- Without arguments, telemetry is this node's own. With raw=true it is the latest report from each peer. A report is
  dropped within about 30 seconds of its peer disconnecting, or once it is 130 seconds old without a refresh.
- Each report is signed with the peer's node ID, which proves which node sent it, not that its numbers are right.
  Peers report their own block, cemented, unchecked, account and peer counts, version and bandwidth cap.
- A peer that is itself syncing or misconfigured reports low counts, so compare against the median of many peers, as
  diagnose_sync does, rather than against any one peer or the maximum.""",
    },
}


def lookup(topic: str | None) -> dict[str, object]:
    if not topic:
        return {"topics": {name: entry["summary"] for name, entry in TOPICS.items()}}
    key = topic.strip().lower()
    if key not in TOPICS:
        raise ValueError(f"unknown topic {topic!r}; topics are {', '.join(TOPICS)}")
    entry = TOPICS[key]
    return {"topic": key, "text": entry["text"], "sources": entry["sources"]}
