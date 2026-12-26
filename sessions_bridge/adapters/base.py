from __future__ import annotations

import dataclasses
import shutil
import uuid
from pathlib import Path
from typing import Optional

from ..model import Session


@dataclasses.dataclass
class LoadOptions:
    source: Optional[Path] = None
    session_filter: Optional[str] = None
    session_ids: Optional[set[str]] = None
    cwd_filter: Optional[str] = None
    since_filter: Optional[str] = None
    limit: Optional[int] = None
    include_tools: bool = False
    include_reasoning: bool = False
    include_developer: bool = False
    include_compacted: bool = False
    include_subagents: bool = False
    keep_boilerplate: bool = False


@dataclasses.dataclass
class ImportOptions:
    target: Optional[Path] = None
    overwrite: bool = False
    dry_run: bool = False
    backup: bool = True
    max_messages: Optional[int] = 200
    project_id: Optional[str] = None
    model: Optional[str] = None
    mode: Optional[str] = None
    t3_provider: Optional[str] = None
    empty: bool = False
    max_context_chars: int = 24000


@dataclasses.dataclass
class ImportResult:
    target_harness: str
    source_harness: str
    session_id: str
    target_id: str
    title: str
    status: str  # "imported" | "overwritten" | "skipped_existing" | "bundled" | "dry_run" | "error"
    message_count: int = 0
    detail: str = ""
    error: Optional[str] = None

    @property
    def thread_id(self) -> str:
        return self.target_id

    @property
    def output_file(self) -> Optional[str]:
        return self.detail or None

    @property
    def conversation_id(self) -> Optional[str]:
        return self.target_id or None


@dataclasses.dataclass
class DeleteOptions:
    target: Optional[Path] = None
    dry_run: bool = False
    backup: bool = True
    permanent: bool = False
    trash_dir: Optional[Path] = None


@dataclasses.dataclass
class DeleteResult:
    harness: str
    session_id: str
    title: str
    status: str  # "trashed" | "deleted" | "dry_run" | "not_found" | "error"
    detail: str = ""
    removed_paths: list[str] = dataclasses.field(default_factory=list)
    error: Optional[str] = None


@dataclasses.dataclass
class HarnessStatus:
    name: str
    display_name: str
    installed: bool
    can_read: bool
    can_write: bool
    session_count: Optional[int]
    locations: list[str]
    binary: Optional[str] = None
    note: str = ""


class HarnessAdapter:
    name: str = ""
    aliases: tuple[str, ...] = ()
    display_name: str = ""
    can_read: bool = True
    can_write: bool = True
    can_delete: bool = True

    def detect(self) -> HarnessStatus:
        raise NotImplementedError

    def load_sessions(self, options: LoadOptions) -> list[Session]:
        raise NotImplementedError

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        raise NotImplementedError

    def delete_sessions(self, sessions: list[Session], options: DeleteOptions) -> list[DeleteResult]:
        raise NotImplementedError


def find_binary(*candidates: str) -> Optional[str]:
    for cand in candidates:
        found = shutil.which(cand)
        if found:
            return found
        for prefix in (
            Path.home() / ".local" / "bin" / cand,
            Path.home() / ".t3" / "bin" / cand,
            Path("/opt/homebrew/bin") / cand,
            Path("/usr/local/bin") / cand,
        ):
            if prefix.exists():
                return str(prefix)
    return None


def deterministic_uuid(namespace: str, raw_id: str) -> str:
    """Return raw_id if already a valid UUID, else deterministic UUIDv5."""
    try:
        return str(uuid.UUID(str(raw_id)))
    except Exception:
        ns = uuid.uuid5(uuid.NAMESPACE_URL, f"sessions-bridge:{namespace}")
        return str(uuid.uuid5(ns, str(raw_id)))


def filter_sessions(sessions: list[Session], options: LoadOptions) -> list[Session]:
    out = sessions
    if options.session_ids:
        wanted = options.session_ids
        out = [s for s in out if s.session_id in wanted]
    if options.session_filter:
        sf = options.session_filter.lower()
        out = [s for s in out if sf in s.session_id.lower() or sf in s.title.lower()]
    if options.cwd_filter:
        cf = options.cwd_filter
        out = [s for s in out if cf in (s.cwd or "")]
    if options.since_filter:
        since = options.since_filter
        out = [s for s in out if (s.updated_at or s.created_at) >= since]
    out.sort(key=lambda s: s.updated_at or s.created_at, reverse=True)
    if options.limit and options.limit > 0:
        out = out[: options.limit]
    return out


def trim_messages(messages, max_messages: Optional[int]):
    chat_msgs = [m for m in messages if m.role in ("user", "assistant")]
    if not max_messages or max_messages <= 0 or len(chat_msgs) <= max_messages:
        return chat_msgs, 0
    if max_messages == 1:
        return [chat_msgs[0]], len(chat_msgs) - 1
    first_user_idx = next((i for i, m in enumerate(chat_msgs) if m.role == "user"), 0)
    tail_count = max_messages - 1
    kept = [chat_msgs[first_user_idx]] + chat_msgs[-tail_count:]
    dropped = len(chat_msgs) - len(kept)
    return kept, max(0, dropped)
