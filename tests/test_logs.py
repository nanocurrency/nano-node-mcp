import itertools
import os
import sys
import time
from datetime import datetime, timezone

import httpx
import pytest
from mcp import Client

from nano_mcp import logs
from nano_mcp.logs import LogReader, normalize, parse_time, read_entries
from nano_mcp.rpc import NodeRpc
from nano_mcp.server import create_server

OLD_SESSION = "log_2026-12-01_08-00-00_1111111"
SESSION = "log_2026-12-13_10-00-00_2222222"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def write(directory, name, lines, modified=None):
    path = directory / name
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    if modified:
        stamp = datetime.fromisoformat(modified).timestamp()
        os.utime(path, (stamp, stamp))
    return path


@pytest.fixture
def log_dir(tmp_path):
    write(
        tmp_path,
        f"{OLD_SESSION}.log",
        [
            "[2026-12-01 08:00:00.000] [node] [info] Version: V27.1",
            "[2026-12-01 08:00:00.001] [node] [info] Active network: beta",
            "[2026-12-01 09:00:00.000] [network] [error] old session error",
        ],
        modified="2026-12-01 09:00:00",
    )
    # The current session has rotated twice; .2 is the oldest file and the unnumbered file is the newest
    write(
        tmp_path,
        f"{SESSION}.2.log",
        [
            "[2026-12-13 10:00:00.000] [node] [info] Version: V28.2",
            "[2026-12-13 10:00:00.001] [node] [info] Active network: live",
            "[2026-12-13 10:01:00.000] [network] [warning] Connection to [::ffff:10.0.0.1]:7075 refused",
        ],
        modified="2026-12-13 10:01:00",
    )
    write(
        tmp_path,
        f"{SESSION}.1.log",
        [
            "[2026-12-13 10:02:00.000] [network] [warning] Connection to [::ffff:10.0.0.2]:7075 refused",
            "[2026-12-13 10:03:00.000] [election] [info] Election started",
        ],
        modified="2026-12-13 10:03:00",
    )
    write(
        tmp_path,
        f"{SESSION}.log",
        [
            "[2026-12-13 10:04:00.000] [network::tcp_listener] [info] Accepted connection",
            "[2026-12-13 10:05:00.000] [ledger] [error] Block 9F0E444C69F77A49BD0BE89DB92C38FE713E0963165CCA12FAF5712D7657120F failed",
            "  first continuation line",
            "  second continuation line",
            "[2026-12-13 10:06:00.000] [network] [warning] Connection to 10.0.0.3:7075 refused",
        ],
        modified="2026-12-13 10:06:00",
    )
    write(tmp_path, "config-node.toml", ["[node]"])
    return tmp_path


def messages(result):
    return [e["message"].split("\n")[0] for e in result["entries"]]


def test_sessions_listed_newest_first_with_files_oldest_first(log_dir):
    result = LogReader(log_dir).list_sessions()
    assert result["total_sessions"] == 2
    current, old = result["sessions"]
    assert current["session"] == SESSION
    assert current["started"] == "2026-12-13 10:00:00"
    assert (current["version"], current["network"]) == ("V28.2", "live")
    assert [f["name"] for f in current["files"]] == [f"{SESSION}.2.log", f"{SESSION}.1.log", f"{SESSION}.log"]
    assert (old["version"], old["network"]) == ("V27.1", "beta")


def test_tail_spans_rotated_files_in_order(log_dir):
    result = LogReader(log_dir).search(limit=4)
    assert messages(result) == [
        "Election started",
        "Accepted connection",
        "Block 9F0E444C69F77A49BD0BE89DB92C38FE713E0963165CCA12FAF5712D7657120F failed",
        "Connection to 10.0.0.3:7075 refused",
    ]
    assert result["truncated"]


def test_continuation_lines_join_the_previous_entry(log_dir):
    result = LogReader(log_dir).search(min_level="error")
    assert result["entries"][0]["message"].endswith("failed\n  first continuation line\n  second continuation line")
    assert not result["truncated"]


def test_filters(log_dir):
    reader = LogReader(log_dir)
    assert len(reader.search(min_level="warn")["entries"]) == 4
    # A type matches its details as well
    assert messages(reader.search(types=["network"], min_level="info"))[-2:] == ["Accepted connection", "Connection to 10.0.0.3:7075 refused"]
    assert messages(reader.search(types=["network::tcp_listener"])) == ["Accepted connection"]
    assert messages(reader.search(text="CONTINUATION")) == ["Block 9F0E444C69F77A49BD0BE89DB92C38FE713E0963165CCA12FAF5712D7657120F failed"]
    assert len(reader.search(text=r"10\.0\.0\.[12]", regex=True)["entries"]) == 2
    assert messages(reader.search(since="2026-12-13 10:02", until="2026-12-13 10:03:30")) == [
        "Connection to [::ffff:10.0.0.2]:7075 refused",
        "Election started",
    ]


def test_regex_that_backtracks_too_long_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(logs, "REGEX_SECONDS", 0.2)
    write(tmp_path, f"{SESSION}.log", [f"[2026-12-13 10:00:00.000] [node] [info] {'a' * 40}!"] * 3)
    started = time.monotonic()
    with pytest.raises(ValueError, match="took longer"):
        LogReader(tmp_path).search(text="(a|aa)+$", regex=True)
    assert time.monotonic() - started < 2


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to rename a file another handle holds open")
def test_node_can_rotate_a_log_file_while_it_is_read(log_dir):
    # spdlog rotates by renaming the live file over older ones, and truncates the live file when that fails
    path = log_dir / f"{SESSION}.log"
    older = log_dir / f"{SESSION}.1.log"
    entries = read_entries(path)
    next(entries)
    os.replace(path, older)
    entries.close()
    assert older.exists() and not path.exists()


def test_sessions(log_dir):
    reader = LogReader(log_dir)
    assert messages(reader.search(session=OLD_SESSION, min_level="error")) == ["old session error"]
    assert messages(reader.search(session="all", min_level="error")) == [
        "old session error",
        "Block 9F0E444C69F77A49BD0BE89DB92C38FE713E0963165CCA12FAF5712D7657120F failed",
    ]
    for bad in ("log_missing", "../config-node", "config-node.toml"):
        with pytest.raises(ValueError, match="unknown session"):
            reader.search(session=bad)


def test_partly_written_last_line_is_skipped(log_dir):
    with open(log_dir / f"{SESSION}.log", "a", encoding="utf-8") as file:
        file.write("[2026-12-13 10:07:00.000] [network] [warning] Connection to [::ffff:10.")
    assert messages(LogReader(log_dir).search(limit=1)) == ["Connection to 10.0.0.3:7075 refused"]


def test_files_last_written_before_since_are_not_read(log_dir):
    # Corrupt the oldest file but keep its timestamp; a window after it must not touch it
    stale = log_dir / f"{SESSION}.2.log"
    stamp = stale.stat().st_mtime
    stale.write_bytes(b"\xff\xfe garbage")
    os.utime(stale, (stamp, stamp))
    assert len(LogReader(log_dir).search(since="2026-12-13 10:01:30")["entries"]) == 5


def test_summary_groups_problems_by_shape(log_dir):
    result = LogReader(log_dir).summary()
    assert result["entries"] == 8
    assert (result["first"], result["last"]) == ("2026-12-13 10:00:00.000", "2026-12-13 10:06:00.000")
    assert result["by_level"] == {"error": 1, "warning": 3, "info": 4}
    error, refused = result["problems"]
    assert (error["level"], error["pattern"]) == ("error", "Block <hex> failed")
    assert refused["pattern"] == "Connection to <endpoint> refused"
    assert (refused["count"], refused["first"], refused["last"]) == (3, "2026-12-13 10:01:00.000", "2026-12-13 10:06:00.000")
    assert refused["example"] == "Connection to 10.0.0.3:7075 refused"


def test_normalize():
    assert normalize("Vote from nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3 for 12 blocks") == "Vote from <account> for <n> blocks"
    assert normalize("took 1.5 s\nmore") == "took <n> s"


def test_parse_time():
    now = datetime(2026, 12, 13, 12, 0, 0)
    assert parse_time("15m", now) == "2026-12-13 11:45:00.000"
    assert parse_time("1d", now) == "2026-12-12 12:00:00.000"
    assert parse_time("2026-12-13T09:30", now) == "2026-12-13 09:30:00.000"
    with pytest.raises(ValueError):
        parse_time("yesterday", now)
    for too_far in ("99999999d", "1000000000d", "100000000000000000000s"):
        with pytest.raises(ValueError, match="further than dates go"):
            parse_time(too_far, now)


def test_parse_time_converts_an_offset_to_local_time():
    local = datetime(2026, 12, 13, 9, 30, tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S.000")
    assert parse_time("2026-12-13T09:30:00Z") == local
    assert parse_time("2026-12-13 11:30+02:00") == local


def test_search_reads_again_when_the_node_rotates_meanwhile(log_dir, monkeypatch):
    read = logs.read_entries
    rotated = False

    def rotate_after_first_read(path):
        nonlocal rotated
        yield from read(path)
        if not rotated:
            # As spdlog does: every file of the live session moves one number up and a new file starts
            rotated = True
            for index in (2, 1):
                os.replace(log_dir / f"{SESSION}.{index}.log", log_dir / f"{SESSION}.{index + 1}.log")
            os.replace(log_dir / f"{SESSION}.log", log_dir / f"{SESSION}.1.log")
            write(log_dir, f"{SESSION}.log", ["[2026-12-13 10:07:00.000] [node] [info] After rotation"])

    monkeypatch.setattr(logs, "read_entries", rotate_after_first_read)
    result = LogReader(log_dir).search(limit=8)
    assert rotated
    # Every entry once, in order, including the one written after the rotation
    assert messages(result) == [
        "Active network: live",
        "Connection to [::ffff:10.0.0.1]:7075 refused",
        "Connection to [::ffff:10.0.0.2]:7075 refused",
        "Election started",
        "Accepted connection",
        "Block 9F0E444C69F77A49BD0BE89DB92C38FE713E0963165CCA12FAF5712D7657120F failed",
        "Connection to 10.0.0.3:7075 refused",
        "After rotation",
    ]


def test_reading_gives_up_when_the_node_keeps_rotating(log_dir, monkeypatch):
    read = logs.read_entries
    rotations = itertools.count(9)

    def rotate_live_file(path):
        yield from read(path)
        live = log_dir / f"{SESSION}.log"
        # A fresh number each time, since replacing a file frees its inode and Linux hands it to the next live file,
        # which would cycle the same inodes back onto the same paths and make the files look unchanged
        os.replace(live, log_dir / f"{SESSION}.{next(rotations)}.log")
        live.write_text("")

    monkeypatch.setattr(logs, "read_entries", rotate_live_file)
    with pytest.raises(ValueError, match="rotated its log files"):
        LogReader(log_dir).summary()


def test_missing_directory_is_reported(tmp_path):
    with pytest.raises(ValueError, match="cannot read log directory"):
        LogReader(tmp_path / "missing").search()


def make_client(logs):
    rpc = NodeRpc("http://node.test", transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    return Client(create_server(rpc, logs))


@pytest.mark.anyio
async def test_log_tools_only_registered_with_a_log_directory(log_dir):
    async with make_client(None) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
    assert not names & {"log_files", "log_search", "log_summary"}
    async with make_client(LogReader(log_dir)) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert {"log_files", "log_search", "log_summary"} <= tools.keys()
    assert all(tools[name].annotations.read_only_hint for name in ("log_files", "log_search", "log_summary"))


@pytest.mark.anyio
async def test_log_tools_over_mcp(log_dir):
    async with make_client(LogReader(log_dir)) as client:
        result = await client.call_tool("log_search", {"min_level": "error", "session": "all", "limit": 1})
        bad_level = await client.call_tool("log_search", {"min_level": "loud"})
        bad_regex = await client.call_tool("log_search", {"text": "(", "regex": True})
        summary = await client.call_tool("log_summary", {"top": 1})
    assert not result.is_error
    assert result.structured_content["entries"][0]["level"] == "error"
    assert result.structured_content["truncated"]
    assert bad_level.is_error and bad_regex.is_error
    assert len(summary.structured_content["problems"]) == 1
