"""Read-only access to the node's log files, parsed into entries."""

import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from stat import S_ISREG
from typing import IO, Any, Callable, Iterable, Iterator, TypeVar

import regex

T = TypeVar("T")

LEVELS = ("trace", "debug", "info", "warning", "error", "critical")
_LEVEL_RANK = {name: rank for rank, name in enumerate(LEVELS)}
_LEVEL_ALIASES = {"warn": "warning", "err": "error"}

# spdlog's default pattern, which the node uses for its log files: [%Y-%m-%d %H:%M:%S.%e] [%n] [%l] %v
_ENTRY_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\] \[([^\]]+)\] \[(" + "|".join(LEVELS) + r")\] ?(.*)$")
# One file per node start, log_<local start time>.log, which spdlog rotates to log_<start>.<n>.log with higher n older
_FILE_RE = re.compile(r"^(log_[^.]+)(?:\.(\d+))?\.log$")
_SESSION_START_RE = re.compile(r"^log_(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})")
_RELATIVE_RE = re.compile(r"^(\d+)\s*([smhd])$")
_RELATIVE_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}

MAX_MESSAGE_CHARS = 2000
MAX_SESSIONS_LISTED = 50
# Reads of a log the node keeps rotating meanwhile, before giving up
ROTATION_ATTEMPTS = 3
# Matching time one search may spend in a caller's regular expression, which can backtrack for ever otherwise
REGEX_SECONDS = 10.0

# Variable parts of a message, replaced so that repeats of the same problem group together
_NORMALIZERS = [
    (re.compile(r"(?:nano|xrb)_[13][13456789abcdefghijkmnopqrstuwxyz]{59}"), "<account>"),
    (re.compile(r"\[[0-9A-Fa-f:.]+\]:\d+|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<endpoint>"),
    (re.compile(r"\b[0-9A-Fa-f]{16,}\b"), "<hex>"),
    (re.compile(r"\d+(?:\.\d+)?"), "<n>"),
]


@dataclass
class Entry:
    time: str  # node local time, in the fixed width format of the log so it compares as a string
    type: str  # logger type, optionally followed by ::detail
    level: str
    message: str

    def to_dict(self) -> dict[str, str]:
        message = self.message
        if len(message) > MAX_MESSAGE_CHARS:
            message = message[:MAX_MESSAGE_CHARS] + f"... [{len(self.message) - MAX_MESSAGE_CHARS} more characters]"
        return {"time": self.time, "type": self.type, "level": self.level, "message": message}


@dataclass
class LogFile:
    path: Path
    session: str
    index: int  # 0 for the file the node writes to, higher is older
    identity: tuple[int, int]  # device and file id, which a rename keeps and a new file does not


def default_log_dir() -> Path:
    """The log directory of a live network node using its default data path, as nano::working_path picks it."""
    if os.environ.get("NANO_LOG_DIR"):
        return Path(os.environ["NANO_LOG_DIR"])
    if os.environ.get("NANO_APP_PATH"):
        app_path = Path(os.environ["NANO_APP_PATH"])
    elif sys.platform == "win32":
        app_path = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        app_path = Path.home() / "Library"
    else:
        app_path = Path.home()
    return app_path / "Nano" / "log"


def parse_level(value: str) -> str:
    level = _LEVEL_ALIASES.get(value.strip().lower(), value.strip().lower())
    if level not in _LEVEL_RANK:
        raise ValueError(f"level must be one of {', '.join(LEVELS)}")
    return level


def parse_time(value: str, now: datetime | None = None) -> str:
    """Turn '15m', '2h', '1d' (before now) or an ISO date and time into the log's timestamp format."""
    text = value.strip()
    if match := _RELATIVE_RE.match(text):
        try:
            moment = (now or datetime.now()) - timedelta(**{_RELATIVE_UNITS[match[2]]: int(match[1])})
        except (OverflowError, ValueError):
            raise ValueError(f"{value!r} reaches back further than dates go") from None
    else:
        iso = text.replace("T", " ")
        if iso[-1:] in ("Z", "z"):
            # Python before 3.11 does not read a Z suffix
            iso = iso[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(iso)
            if moment.tzinfo:
                # The log is in the local time of the node, which writes it on this machine
                moment = moment.astimezone().replace(tzinfo=None)
        except (OverflowError, ValueError):
            raise ValueError(f"expected a duration such as 15m, 2h or 1d, or a local time such as 2026-12-13 14:05, got {value!r}") from None
    return moment.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def normalize(message: str) -> str:
    first_line = message.split("\n", 1)[0]
    for pattern, replacement in _NORMALIZERS:
        first_line = pattern.sub(replacement, first_line)
    return first_line


def _session_start(session: str) -> str | None:
    match = _SESSION_START_RE.match(session)
    return f"{match[1]} {match[2]}:{match[3]}:{match[4]}" if match else None


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _GENERIC_READ = 0x80000000
    _SHARE_ALL = 0x1 | 0x2 | 0x4  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    _OPEN_EXISTING = 3
    _INVALID_HANDLE = wintypes.HANDLE(-1).value

    def _open_log(path: Path) -> IO[str]:
        # Python's open() leaves out FILE_SHARE_DELETE, so while it holds a log the node cannot rename it to rotate,
        # and spdlog then truncates the live file. Sharing delete lets the node rename and remove files under us.
        handle = _kernel32.CreateFileW(str(path), _GENERIC_READ, _SHARE_ALL, None, _OPEN_EXISTING, 0, None)
        if handle in (None, _INVALID_HANDLE):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except BaseException:
            _kernel32.CloseHandle(handle)
            raise
        return open(fd, encoding="utf-8", errors="replace")

else:

    def _open_log(path: Path) -> IO[str]:
        return open(path, encoding="utf-8", errors="replace")


def read_entries(path: Path) -> Iterator[Entry]:
    """Entries of one file in order. Lines that don't start an entry continue the previous one's message."""
    current: Entry | None = None
    with _open_log(path) as file:
        for line in file:
            if not line.endswith("\n"):
                # The node writes in buffered blocks, so a live file can end partway through an entry
                break
            line = line.rstrip("\r\n")
            if match := _ENTRY_RE.match(line):
                if current:
                    yield current
                current = Entry(match[1], match[2], match[3], match[4])
            elif current:
                current.message += "\n" + line
    if current:
        yield current


class LogReader:
    def __init__(self, directory: Path):
        self.directory = directory

    def files(self) -> dict[str, list[LogFile]]:
        """Log files grouped by session, newest session first and each session's files oldest first."""
        sessions: dict[str, list[LogFile]] = {}
        try:
            paths = list(self.directory.iterdir())
        except OSError as e:
            raise ValueError(f"cannot read log directory {self.directory}: {e}") from e
        for path in paths:
            if not (match := _FILE_RE.match(path.name)):
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue  # rotated away since the listing
            if S_ISREG(stat.st_mode):
                sessions.setdefault(match[1], []).append(LogFile(path, match[1], int(match[2] or 0), (stat.st_dev, stat.st_ino)))
        for files in sessions.values():
            files.sort(key=lambda f: f.index, reverse=True)
        return dict(sorted(sessions.items(), reverse=True))

    def select(self, session: str, sessions: dict[str, list[LogFile]] | None = None) -> list[LogFile]:
        """Files of the named session, of the latest one, or of every session, in chronological order."""
        sessions = self.files() if sessions is None else sessions
        if not sessions:
            raise ValueError(f"no log files in {self.directory}")
        if session == "latest":
            return next(iter(sessions.values()))
        if session == "all":
            return [f for files in reversed(sessions.values()) for f in files]
        if session not in sessions:
            raise ValueError(f"unknown session {session!r}; list them with log_files")
        return sessions[session]

    def list_sessions(self) -> dict[str, Any]:
        sessions = self.files()
        listed = []
        for session, files in list(sessions.items())[:MAX_SESSIONS_LISTED]:
            info: dict[str, Any] = {"session": session, "started": _session_start(session)}
            info.update(_session_header(files[0].path))
            info["files"] = [
                {
                    "name": f.path.name,
                    "size_bytes": (stat := f.path.stat()).st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                }
                for f in files
            ]
            listed.append(info)
        return {"directory": str(self.directory), "total_sessions": len(sessions), "sessions": listed}

    def search(
        self,
        session: str = "latest",
        text: str | None = None,
        regex: bool = False,
        min_level: str | None = None,
        types: list[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """The newest 'limit' matching entries in chronological order. Files are read newest first and
        reading stops once enough entries match, so tailing a large log stays cheap."""
        match = _matcher(text, regex, min_level, types, since, until)
        return self._read_consistently(session, since, until, lambda files: _newest(files, match, limit))

    def summary(self, session: str = "latest", since: str | None = None, until: str | None = None, top: int = 25) -> dict[str, Any]:
        """Counts by level and type, and the most frequent warnings and errors grouped by message shape."""
        match = _matcher(None, False, None, None, since, until)
        return self._read_consistently(session, since, until, lambda files: _summarize(files, match, top))

    def _read_consistently(self, session: str, since: str | None, until: str | None, read: Callable[[list[LogFile]], T]) -> T:
        """read over the session's files in the time window, repeated if the node rotated them meanwhile. spdlog rotates
        by renaming every file of the live session one number up, so a rotation partway through a read moves entries
        between paths still to be read, and the read would repeat some and skip others."""
        for _ in range(ROTATION_ATTEMPTS):
            sessions = self.files()
            try:
                result = read(_in_window(self.select(session, sessions), since, until))
            except FileNotFoundError:
                continue  # the rotation removed the oldest file
            if _identities(self.files()) == _identities(sessions):
                return result
        raise ValueError("the node rotated its log files during every attempt to read them; try again")


def _identities(sessions: dict[str, list[LogFile]]) -> dict[Path, tuple[int, int]]:
    return {f.path: f.identity for files in sessions.values() for f in files}


def _newest(files: list[LogFile], match: Callable[[Entry], bool], limit: int) -> dict[str, Any]:
    # Newest file first, stopping once enough entries match
    found: list[Entry] = []
    truncated = False
    for position, log_file in enumerate(reversed(files)):
        found = [e for e in read_entries(log_file.path) if match(e)] + found
        if len(found) >= limit:
            truncated = len(found) > limit or position + 1 < len(files)
            found = found[-limit:]
            break
    return {"entries": [e.to_dict() for e in found], "returned": len(found), "truncated": truncated}


def _summarize(files: list[LogFile], match: Callable[[Entry], bool], top: int) -> dict[str, Any]:
    by_level: Counter[str] = Counter()
    by_type: Counter[str] = Counter()
    problems: dict[tuple[str, str, str], dict[str, Any]] = {}
    first = last = None
    for entry in _entries(files):
        if not match(entry):
            continue
        first = first or entry.time
        last = entry.time
        by_level[entry.level] += 1
        by_type[entry.type] += 1
        if _LEVEL_RANK[entry.level] >= _LEVEL_RANK["warning"]:
            key = (entry.level, entry.type, normalize(entry.message))
            problem = problems.setdefault(key, {"level": key[0], "type": key[1], "pattern": key[2], "count": 0, "first": entry.time})
            problem["count"] += 1
            problem["last"] = entry.time
            problem["example"] = entry
    ranked = sorted(problems.values(), key=lambda p: (_LEVEL_RANK[p["level"]], p["count"]), reverse=True)[:top]
    for problem in ranked:
        problem["example"] = problem["example"].to_dict()["message"]
    return {
        "files": [f.path.name for f in files],
        "entries": sum(by_level.values()),
        "first": first,
        "last": last,
        "by_level": {level: by_level[level] for level in reversed(LEVELS) if by_level[level]},
        "by_type": dict(by_type.most_common(top)),
        "distinct_problems": len(problems),
        "problems": ranked,
    }


def _entries(files: Iterable[LogFile]) -> Iterator[Entry]:
    for log_file in files:
        yield from read_entries(log_file.path)


def _in_window(files: list[LogFile], since: str | None, until: str | None) -> list[LogFile]:
    # A file last written before 'since' or whose session started after 'until' holds nothing in the window
    since_time = parse_time(since) if since else None
    until_time = parse_time(until) if until else None
    kept = []
    for log_file in files:
        if since_time:
            modified = datetime.fromtimestamp(log_file.path.stat().st_mtime + 1).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            if modified < since_time:
                continue
        start = _session_start(log_file.session)
        if until_time and start and start > until_time:
            continue
        kept.append(log_file)
    return kept


def _matcher(text: str | None, regex: bool, min_level: str | None, types: list[str] | None, since: str | None, until: str | None):
    if text and regex:
        text_matches = _regex_matcher(text)
    elif text:
        needle = text.lower()
        text_matches = lambda message: needle in message.lower()  # noqa: E731
    else:
        text_matches = None
    rank = _LEVEL_RANK[parse_level(min_level)] if min_level else 0
    wanted = tuple(t.strip().lower() for t in types or [] if t.strip())
    since_time = parse_time(since) if since else None
    until_time = parse_time(until) if until else None

    def match(entry: Entry) -> bool:
        if _LEVEL_RANK[entry.level] < rank:
            return False
        if since_time and entry.time < since_time:
            return False
        if until_time and entry.time > until_time:
            return False
        if wanted and not any(entry.type == t or entry.type.startswith(t + "::") for t in wanted):
            return False
        return text_matches is None or text_matches(entry.message)

    return match


def _regex_matcher(text: str):
    try:
        pattern = regex.compile(text, regex.IGNORECASE)
    except regex.error as e:
        raise ValueError(f"invalid regular expression: {e}") from e
    remaining = REGEX_SECONDS

    def text_matches(message: str) -> bool:
        nonlocal remaining
        started = time.monotonic()
        try:
            if remaining <= 0:
                raise TimeoutError
            found = pattern.search(message, timeout=remaining) is not None
        except TimeoutError:
            raise ValueError(f"the regular expression took longer than {REGEX_SECONDS:g}s to match; simplify it or search without regex") from None
        remaining -= time.monotonic() - started
        return found

    return text_matches


def _session_header(path: Path) -> dict[str, str]:
    """Version and network a session's node reported at startup, when its first file still holds them."""
    header: dict[str, str] = {}
    for count, entry in enumerate(read_entries(path)):
        if entry.type == "node" and entry.message.startswith("Version: "):
            header["version"] = entry.message.removeprefix("Version: ")
        elif entry.type == "node" and entry.message.startswith("Active network: "):
            header["network"] = entry.message.removeprefix("Active network: ")
        if len(header) == 2 or count >= 200:
            break
    return header
