from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..model import (
    ChatMessage,
    Session,
    SourceFileInfo,
    ToolEvent,
    derive_title,
    normalize_iso_timestamp,
    strip_harness_boilerplate,
)
from .base import (
    HarnessAdapter,
    HarnessStatus,
    ImportOptions,
    ImportResult,
    LoadOptions,
    deterministic_uuid,
    filter_sessions,
    find_binary,
    trim_messages,
)


DEFAULT_OPENCODE_DATA_DIR = Path.home() / ".local" / "share" / "opencode"
DEFAULT_OPENCODE_CONFIG_DIR = Path.home() / ".config" / "opencode"
DEFAULT_OPENCODE_APP = Path("/Applications/OpenCode.app")
DEFAULT_OPENCODE_RUNE_DIR = Path.home() / "Library" / "Application Support" / "rune-opencode.stable"


_OPENCODE_MINIMAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS project (
    id TEXT PRIMARY KEY,
    worktree TEXT NOT NULL,
    vcs TEXT,
    name TEXT,
    icon_url TEXT,
    icon_url_override TEXT,
    icon_color TEXT,
    time_created INTEGER NOT NULL,
    time_updated INTEGER NOT NULL,
    time_initialized INTEGER,
    time_active INTEGER DEFAULT 0 NOT NULL,
    time_archived INTEGER,
    sandboxes TEXT NOT NULL DEFAULT '[]',
    commands TEXT
);
CREATE TABLE IF NOT EXISTS event_sequence (
    aggregate_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    owner_id TEXT
);
CREATE TABLE IF NOT EXISTS session_v2 (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    workspace_id TEXT,
    parent_id TEXT,
    fork_session_id TEXT,
    fork_boundary TEXT,
    slug TEXT NOT NULL,
    directory TEXT NOT NULL,
    path TEXT,
    title TEXT,
    version TEXT NOT NULL,
    share_url TEXT,
    summary_additions INTEGER,
    summary_deletions INTEGER,
    summary_files INTEGER,
    summary_diffs TEXT,
    metadata TEXT,
    cost REAL DEFAULT 0 NOT NULL,
    tokens_input INTEGER DEFAULT 0 NOT NULL,
    tokens_output INTEGER DEFAULT 0 NOT NULL,
    tokens_reasoning INTEGER DEFAULT 0 NOT NULL,
    tokens_cache_read INTEGER DEFAULT 0 NOT NULL,
    tokens_cache_write INTEGER DEFAULT 0 NOT NULL,
    revert TEXT,
    permission TEXT,
    agent TEXT,
    model TEXT,
    time_created INTEGER NOT NULL,
    time_updated INTEGER NOT NULL,
    time_busy INTEGER,
    time_idle INTEGER,
    time_viewed INTEGER,
    idle_outcome TEXT,
    time_compacting INTEGER,
    time_archived INTEGER,
    time_suspended INTEGER,
    resume_attempts INTEGER DEFAULT 0 NOT NULL,
    doorbell INTEGER DEFAULT 0 NOT NULL
);
CREATE TABLE IF NOT EXISTS session_message (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    type TEXT NOT NULL,
    seq INTEGER NOT NULL,
    time_created INTEGER NOT NULL,
    time_updated INTEGER NOT NULL,
    data TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS session_message_session_seq_idx ON session_message (session_id, seq);
CREATE TABLE IF NOT EXISTS session_part (
    message_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    type TEXT NOT NULL,
    call_id TEXT,
    time_created INTEGER NOT NULL,
    time_updated INTEGER NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (message_id, ordinal)
);
"""


def _find_opencode_binary() -> Optional[str]:
    binary = find_binary("opencode")
    if binary:
        return binary
    cli_root = DEFAULT_OPENCODE_RUNE_DIR / "cli"
    if cli_root.exists():
        for candidate in sorted(cli_root.glob("*/opencode-cli"), reverse=True):
            if candidate.is_file():
                return str(candidate)
    if (DEFAULT_OPENCODE_APP / "Contents" / "MacOS" / "OpenCode").exists():
        return str(DEFAULT_OPENCODE_APP / "Contents" / "MacOS" / "OpenCode")
    return None


def _iso_to_ms(value: Optional[str], fallback_ms: int) -> int:
    if not value:
        return fallback_ms
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except Exception:
        return fallback_ms


def _json_loads(raw: Any, default: Any) -> Any:
    if not isinstance(raw, str) or not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _open_ro_sqlite(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


class OpenCodeAdapter(HarnessAdapter):
    name = "opencode"
    aliases = ()
    display_name = "OpenCode (~/.local/share/opencode)"
    can_read = True
    can_write = True

    def _storage_dir(self, base: Optional[Path] = None) -> Path:
        root = base or DEFAULT_OPENCODE_DATA_DIR
        return root / "storage" if (root / "storage").exists() or root == DEFAULT_OPENCODE_DATA_DIR else root

    def _db_path(self, base: Optional[Path] = None) -> Optional[Path]:
        if base is None:
            cand = DEFAULT_OPENCODE_DATA_DIR / "opencode.db"
            return cand if cand.exists() else None
        if base.is_file() and base.suffix in (".db", ".sqlite", ".sqlite3"):
            return base
        cand = base / "opencode.db"
        if cand.exists():
            return cand
        return None

    def _target_db_path(self, target: Optional[Path]) -> Optional[Path]:
        if target is None:
            return DEFAULT_OPENCODE_DATA_DIR / "opencode.db"
        if target.suffix in (".db", ".sqlite", ".sqlite3"):
            return target
        if (target / "opencode.db").exists():
            return target / "opencode.db"
        if (target / "storage").exists() or target.name == "storage":
            return None
        return target / "opencode.db"

    def _count_db_sessions(self, db_path: Path) -> int:
        try:
            conn = _open_ro_sqlite(db_path)
            try:
                tables = _table_names(conn)
                if "session_v2" in tables and "session_message" in tables:
                    row = conn.execute(
                        "SELECT COUNT(DISTINCT s.id) FROM session_v2 s "
                        "JOIN session_message m ON m.session_id = s.id "
                        "WHERE m.type IN ('user', 'assistant')"
                    ).fetchone()
                    return int(row[0]) if row else 0
                if "session" in tables and "message" in tables:
                    row = conn.execute(
                        "SELECT COUNT(DISTINCT s.id) FROM session s "
                        "JOIN message m ON m.session_id = s.id"
                    ).fetchone()
                    return int(row[0]) if row else 0
                if "session_v2" in tables:
                    row = conn.execute("SELECT COUNT(*) FROM session_v2").fetchone()
                    return int(row[0]) if row else 0
            finally:
                conn.close()
        except Exception:
            return 0
        return 0

    def detect(self) -> HarnessStatus:
        binary = _find_opencode_binary()
        db_path = self._db_path()
        sess_dir = self._storage_dir() / "session"
        file_count = len(list(sess_dir.rglob("ses_*.json"))) if sess_dir.exists() else 0
        db_count = self._count_db_sessions(db_path) if db_path else 0
        count = max(db_count, file_count) if db_path and file_count else (db_count + file_count)
        installed = (
            binary is not None
            or DEFAULT_OPENCODE_DATA_DIR.exists()
            or DEFAULT_OPENCODE_CONFIG_DIR.exists()
            or DEFAULT_OPENCODE_APP.exists()
            or DEFAULT_OPENCODE_RUNE_DIR.exists()
        )
        locs: list[str] = []
        for p in (
            db_path,
            DEFAULT_OPENCODE_DATA_DIR,
            DEFAULT_OPENCODE_CONFIG_DIR,
            DEFAULT_OPENCODE_APP,
        ):
            if p is not None and p.exists():
                sp = str(p)
                if sp not in locs:
                    locs.append(sp)
        return HarnessStatus(
            name=self.name,
            display_name=self.display_name,
            installed=installed,
            can_read=True,
            can_write=True,
            session_count=count,
            locations=locs,
            binary=binary,
        )

    def _load_from_sqlite_v2(self, conn: sqlite3.Connection, db_path: Path, options: LoadOptions) -> list[Session]:
        st = db_path.stat()
        source_info = SourceFileInfo(str(db_path), st.st_size, int(st.st_mtime * 1000))

        projects: dict[str, str] = {}
        if "project" in _table_names(conn):
            for prow in conn.execute("SELECT id, worktree FROM project"):
                if prow["id"] and prow["worktree"]:
                    projects[str(prow["id"])] = str(prow["worktree"])

        parts_by_msg: dict[str, list[sqlite3.Row]] = {}
        if "session_part" in _table_names(conn):
            for p_row in conn.execute(
                "SELECT message_id, session_id, ordinal, type, call_id, time_created, data "
                "FROM session_part ORDER BY session_id, message_id, ordinal ASC"
            ):
                parts_by_msg.setdefault(str(p_row["message_id"]), []).append(p_row)

        msgs_by_session: dict[str, list[sqlite3.Row]] = {}
        for m_row in conn.execute(
            "SELECT id, session_id, type, seq, time_created, data "
            "FROM session_message ORDER BY session_id, seq ASC, time_created ASC, id ASC"
        ):
            msgs_by_session.setdefault(str(m_row["session_id"]), []).append(m_row)

        sessions: list[Session] = []
        for s_row in conn.execute(
            "SELECT id, project_id, directory, title, version, model, time_created, time_updated "
            "FROM session_v2 ORDER BY time_updated DESC, time_created DESC"
        ):
            sid = str(s_row["id"])
            cwd = str(s_row["directory"] or projects.get(str(s_row["project_id"] or ""), ""))
            title = str(s_row["title"] or "")
            s_model_obj = _json_loads(s_row["model"], {})
            s_model = s_model_obj.get("id") or s_model_obj.get("modelID") if isinstance(s_model_obj, dict) else None
            s_provider = s_model_obj.get("providerID") if isinstance(s_model_obj, dict) else None

            messages: list[ChatMessage] = []
            for m_row in msgs_by_session.get(sid, []):
                mtype = str(m_row["type"] or "").lower()
                if mtype not in ("user", "assistant"):
                    continue
                mid = str(m_row["id"])
                mdata = _json_loads(m_row["data"], {})
                if not isinstance(mdata, dict):
                    mdata = {}
                msg_ts = normalize_iso_timestamp(
                    m_row["time_created"] or (mdata.get("time") or {}).get("created")
                )

                # Extract model info
                m_model: Optional[str] = None
                if isinstance(mdata.get("model"), dict):
                    m_model = mdata["model"].get("id") or mdata["model"].get("modelID")
                elif isinstance(mdata.get("metadata"), dict) and isinstance(mdata["metadata"].get("model"), dict):
                    mm = mdata["metadata"]["model"]
                    m_model = mm.get("modelID") or mm.get("id")

                texts: list[str] = []
                reasoning_items: list[str] = []
                tools: list[ToolEvent] = []

                if mtype == "user" and isinstance(mdata.get("text"), str) and mdata["text"].strip():
                    texts.append(mdata["text"])

                for p_row in parts_by_msg.get(mid, []):
                    ptype = str(p_row["type"] or "")
                    pdata = _json_loads(p_row["data"], {})
                    if not isinstance(pdata, dict):
                        pdata = {}
                    pts = normalize_iso_timestamp(p_row["time_created"]) or msg_ts
                    if ptype == "text":
                        ptxt = pdata.get("text")
                        if isinstance(ptxt, str) and ptxt.strip():
                            if not (mtype == "user" and ptxt in texts):
                                texts.append(ptxt)
                    elif ptype == "reasoning":
                        if options.include_reasoning:
                            rtxt = str(pdata.get("text") or "").strip()
                            if rtxt:
                                reasoning_items.append(rtxt)
                    elif ptype in ("tool", "tool-invocation", "tool_use", "tool-call"):
                        if options.include_tools:
                            tname = str(pdata.get("tool") or pdata.get("name") or ptype)
                            tcall = str(p_row["call_id"] or pdata.get("callID") or "")
                            tstate = pdata.get("state")
                            tcontent = json.dumps(tstate, ensure_ascii=False) if tstate is not None else json.dumps(pdata, ensure_ascii=False)
                            tools.append(ToolEvent(kind="call", name=tname, call_id=tcall, content=tcontent, timestamp=pts))

                if not texts and mtype == "assistant":
                    if isinstance(mdata.get("text"), str) and mdata["text"].strip():
                        texts.append(mdata["text"])
                    elif isinstance(mdata.get("content"), list):
                        for item in mdata["content"]:
                            if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                                texts.append(str(item["text"]))

                raw_body = "\n".join(texts).strip()
                body = raw_body if options.keep_boilerplate else strip_harness_boilerplate(raw_body, "opencode")
                if not body and not tools and not reasoning_items:
                    continue
                messages.append(
                    ChatMessage(
                        role=mtype,
                        text=body,
                        raw_text=raw_body,
                        timestamp=msg_ts,
                        model=m_model or s_model,
                        reasoning=reasoning_items,
                        tools=tools,
                    )
                )

            if not messages:
                continue
            sessions.append(
                Session(
                    session_id=sid,
                    source_harness="opencode",
                    title=title or derive_title(messages, f"OpenCode {sid[:8]}"),
                    created_at=normalize_iso_timestamp(s_row["time_created"]) or normalize_iso_timestamp(st.st_ctime),
                    updated_at=normalize_iso_timestamp(s_row["time_updated"]) or normalize_iso_timestamp(st.st_mtime),
                    cwd=cwd,
                    model=s_model,
                    model_provider=s_provider,
                    cli_version=str(s_row["version"]) if s_row["version"] else None,
                    source_files=[source_info],
                    messages=messages,
                )
            )
        return sessions

    def _load_from_sqlite_v1(self, conn: sqlite3.Connection, db_path: Path, options: LoadOptions) -> list[Session]:
        st = db_path.stat()
        source_info = SourceFileInfo(str(db_path), st.st_size, int(st.st_mtime * 1000))
        parts_by_msg: dict[str, list[dict[str, Any]]] = {}
        if "part" in _table_names(conn):
            for prow in conn.execute("SELECT message_id, data FROM part ORDER BY time_created ASC, id ASC"):
                pdata = _json_loads(prow["data"], {})
                if isinstance(pdata, dict):
                    parts_by_msg.setdefault(str(prow["message_id"]), []).append(pdata)

        msgs_by_sess: dict[str, list[sqlite3.Row]] = {}
        for mrow in conn.execute("SELECT id, session_id, time_created, data FROM message ORDER BY time_created ASC, id ASC"):
            msgs_by_sess.setdefault(str(mrow["session_id"]), []).append(mrow)

        sessions: list[Session] = []
        for srow in conn.execute("SELECT id, directory, title, version, time_created, time_updated FROM session ORDER BY time_updated DESC"):
            sid = str(srow["id"])
            messages: list[ChatMessage] = []
            for mrow in msgs_by_sess.get(sid, []):
                mdata = _json_loads(mrow["data"], {})
                if not isinstance(mdata, dict):
                    continue
                role = str(mdata.get("role") or "assistant")
                texts: list[str] = []
                reasoning_items: list[str] = []
                for pdata in parts_by_msg.get(str(mrow["id"]), []):
                    if pdata.get("type") == "text" and pdata.get("text"):
                        texts.append(str(pdata["text"]))
                    elif pdata.get("type") == "reasoning" and options.include_reasoning and pdata.get("text"):
                        reasoning_items.append(str(pdata["text"]))
                raw_body = "\n".join(texts).strip()
                body = raw_body if options.keep_boilerplate else strip_harness_boilerplate(raw_body, "opencode")
                if not body and not reasoning_items:
                    continue
                messages.append(
                    ChatMessage(
                        role=role,
                        text=body,
                        raw_text=raw_body,
                        timestamp=normalize_iso_timestamp(mrow["time_created"]),
                        model=mdata.get("modelID"),
                        reasoning=reasoning_items,
                    )
                )
            if not messages:
                continue
            sessions.append(
                Session(
                    session_id=sid,
                    source_harness="opencode",
                    title=str(srow["title"] or "") or derive_title(messages, f"OpenCode {sid[:8]}"),
                    created_at=normalize_iso_timestamp(srow["time_created"]) or normalize_iso_timestamp(st.st_ctime),
                    updated_at=normalize_iso_timestamp(srow["time_updated"]) or normalize_iso_timestamp(st.st_mtime),
                    cwd=str(srow["directory"] or ""),
                    cli_version=str(srow["version"]) if srow["version"] else None,
                    source_files=[source_info],
                    messages=messages,
                )
            )
        return sessions

    def _load_from_json_storage(self, storage: Path, options: LoadOptions) -> list[Session]:
        sess_root = storage / "session"
        msg_root = storage / "message"
        part_root = storage / "part"
        if not sess_root.exists():
            return []

        sessions: list[Session] = []
        for sf in sorted(sess_root.rglob("*.json")):
            try:
                sdata = json.loads(sf.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            sid = str(sdata.get("id") or sf.stem)
            cwd = str(sdata.get("directory") or "")
            time_obj = sdata.get("time") or {}
            created_at = normalize_iso_timestamp(time_obj.get("created"))
            updated_at = normalize_iso_timestamp(time_obj.get("updated") or created_at)
            title = str(sdata.get("title") or "")

            messages: list[ChatMessage] = []
            s_msg_dir = msg_root / sid
            if s_msg_dir.exists():
                for mf in sorted(s_msg_dir.glob("*.json")):
                    try:
                        mdata = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
                    except Exception:
                        continue
                    mid = str(mdata.get("id") or mf.stem)
                    role = str(mdata.get("role") or "assistant")
                    mtime = (mdata.get("time") or {}).get("created")
                    parts_dir = part_root / mid
                    texts: list[str] = []
                    if parts_dir.exists():
                        for pf in sorted(parts_dir.glob("*.json")):
                            try:
                                pdata = json.loads(pf.read_text(encoding="utf-8", errors="replace"))
                            except Exception:
                                continue
                            if pdata.get("type") == "text" and pdata.get("text"):
                                texts.append(str(pdata["text"]))
                    raw_body = "\n".join(texts).strip()
                    body = raw_body if options.keep_boilerplate else strip_harness_boilerplate(raw_body, "opencode")
                    if body:
                        messages.append(
                            ChatMessage(
                                role=role,
                                text=body,
                                raw_text=raw_body,
                                timestamp=normalize_iso_timestamp(mtime),
                                model=mdata.get("modelID"),
                            )
                        )
            if not messages:
                continue
            st = sf.stat()
            sessions.append(
                Session(
                    session_id=sid,
                    source_harness="opencode",
                    title=title or derive_title(messages, f"OpenCode {sid[:8]}"),
                    created_at=created_at or normalize_iso_timestamp(st.st_ctime),
                    updated_at=updated_at or normalize_iso_timestamp(st.st_mtime),
                    cwd=cwd,
                    source_files=[SourceFileInfo(str(sf), st.st_size, int(st.st_mtime * 1000))],
                    messages=messages,
                )
            )
        return sessions

    def load_sessions(self, options: LoadOptions) -> list[Session]:
        sessions: list[Session] = []
        seen_ids: set[str] = set()

        db_path = self._db_path(options.source)
        if db_path and db_path.exists():
            try:
                conn = _open_ro_sqlite(db_path)
                try:
                    tables = _table_names(conn)
                    if "session_v2" in tables and "session_message" in tables:
                        for s in self._load_from_sqlite_v2(conn, db_path, options):
                            if s.session_id not in seen_ids:
                                seen_ids.add(s.session_id)
                                sessions.append(s)
                    elif "session" in tables and "message" in tables:
                        for s in self._load_from_sqlite_v1(conn, db_path, options):
                            if s.session_id not in seen_ids:
                                seen_ids.add(s.session_id)
                                sessions.append(s)
                finally:
                    conn.close()
            except Exception:
                pass

        storage = self._storage_dir(options.source)
        for s in self._load_from_json_storage(storage, options):
            if s.session_id not in seen_ids:
                seen_ids.add(s.session_id)
                sessions.append(s)

        return filter_sessions(sessions, options)

    def _import_to_sqlite(self, db_path: Path, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        results: list[ImportResult] = []
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

        existing_ids: set[str] = set()
        if db_path.exists():
            try:
                ro = _open_ro_sqlite(db_path)
                try:
                    if "session_v2" in _table_names(ro):
                        existing_ids = {str(r[0]) for r in ro.execute("SELECT id FROM session_v2")}
                finally:
                    ro.close()
            except Exception:
                existing_ids = set()

        conn: Optional[sqlite3.Connection] = None
        try:
            for s in sessions:
                target_uid = deterministic_uuid(f"opencode:{s.source_harness}", s.session_id)
                sid = f"ses_{target_uid.replace('-', '')[:24]}"
                kept, _ = trim_messages(s.messages, options.max_messages)
                if not kept:
                    continue
                exists = sid in existing_ids
                if exists and not options.overwrite:
                    results.append(ImportResult(self.name, s.source_harness, s.session_id, sid, s.title, "skipped_existing", len(kept), str(db_path)))
                    continue
                if options.dry_run:
                    results.append(ImportResult(self.name, s.source_harness, s.session_id, sid, s.title, "dry_run", len(kept), str(db_path)))
                    continue

                if conn is None:
                    db_path.parent.mkdir(parents=True, exist_ok=True)
                    conn = sqlite3.connect(str(db_path), timeout=10.0)
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA foreign_keys=OFF")
                    conn.executescript(_OPENCODE_MINIMAL_SCHEMA)

                cwd = s.cwd or str(Path.home())
                proj_row = conn.execute("SELECT id FROM project WHERE worktree = ? LIMIT 1", (cwd,)).fetchone()
                if proj_row:
                    proj_id = str(proj_row["id"])
                    conn.execute("UPDATE project SET time_active = MAX(time_active, ?) WHERE id = ?", (now_ms, proj_id))
                else:
                    proj_id = hashlib.sha1(cwd.encode("utf-8")).hexdigest()
                    conn.execute(
                        "INSERT OR IGNORE INTO project "
                        "(id, worktree, vcs, name, time_created, time_updated, time_active, sandboxes) "
                        "VALUES (?, ?, NULL, NULL, ?, ?, ?, '[]')",
                        (proj_id, cwd, now_ms, now_ms, now_ms),
                    )

                if exists:
                    conn.execute("DELETE FROM session_part WHERE session_id = ?", (sid,))
                    conn.execute("DELETE FROM session_message WHERE session_id = ?", (sid,))
                    conn.execute("DELETE FROM event_sequence WHERE aggregate_id = ?", (sid,))
                    conn.execute("DELETE FROM session_v2 WHERE id = ?", (sid,))

                created_ms = _iso_to_ms(s.created_at, now_ms)
                updated_ms = max(created_ms, _iso_to_ms(s.updated_at, now_ms))
                model_id = options.model or s.model or "default"
                provider_id = s.model_provider or "opencode"
                model_json = json.dumps({"id": model_id, "providerID": provider_id}, ensure_ascii=False)
                slug_base = re.sub(r"[^a-z0-9]+", "-", (s.title or "imported").lower()).strip("-")[:20] or "imported"
                slug = f"{slug_base}-{sid[4:10]}"

                conn.execute(
                    "INSERT INTO session_v2 "
                    "(id, project_id, slug, directory, path, title, version, permission, agent, model, "
                    "cost, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write, "
                    "time_created, time_updated, time_busy, time_idle, time_viewed, idle_outcome, resume_attempts, doorbell) "
                    "VALUES (?, ?, ?, ?, '', ?, ?, '[]', 'build', ?, 0.0, 0, 0, 0, 0, 0, ?, ?, ?, ?, ?, 'succeeded', 0, 0)",
                    (
                        sid,
                        proj_id,
                        slug,
                        cwd,
                        s.title,
                        s.cli_version or "2.6.7",
                        model_json,
                        created_ms,
                        updated_ms,
                        updated_ms,
                        updated_ms,
                        updated_ms,
                    ),
                )

                seq = 0
                for idx, m in enumerate(kept):
                    seq = idx + 1
                    m_ms = _iso_to_ms(m.timestamp, created_ms + idx)
                    msg_uid = deterministic_uuid(f"opencode-msg:{sid}", f"{idx}:{m.role}")
                    mid = f"msg_{msg_uid.replace('-', '')[:24]}"
                    msg_model = m.model or model_id
                    if m.role == "user":
                        mdata = {
                            "metadata": {
                                "agent": "build",
                                "model": {"providerID": provider_id, "modelID": msg_model},
                            },
                            "time": {"created": m_ms},
                            "text": m.text,
                        }
                        conn.execute(
                            "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) "
                            "VALUES (?, ?, 'user', ?, ?, ?, ?)",
                            (mid, sid, seq, m_ms, m_ms, json.dumps(mdata, ensure_ascii=False)),
                        )
                    else:
                        mdata = {
                            "time": {"created": m_ms, "completed": m_ms},
                            "agent": "build",
                            "model": {"id": msg_model, "providerID": provider_id, "variant": "default"},
                            "content": [],
                            "finish": "stop",
                            "rawFinish": "stop",
                            "cost": 0,
                            "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                        }
                        conn.execute(
                            "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) "
                            "VALUES (?, ?, 'assistant', ?, ?, ?, ?)",
                            (mid, sid, seq, m_ms, m_ms, json.dumps(mdata, ensure_ascii=False)),
                        )
                        ordinal = 0
                        if m.reasoning:
                            rtxt = "\n\n".join(m.reasoning).strip()
                            if rtxt:
                                conn.execute(
                                    "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, time_created, time_updated, data) "
                                    "VALUES (?, ?, ?, 'reasoning', NULL, ?, ?, ?)",
                                    (mid, sid, ordinal, m_ms, m_ms, json.dumps({"type": "reasoning", "text": rtxt}, ensure_ascii=False)),
                                )
                                ordinal += 1
                        conn.execute(
                            "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, time_created, time_updated, data) "
                            "VALUES (?, ?, ?, 'text', NULL, ?, ?, ?)",
                            (mid, sid, ordinal, m_ms, m_ms, json.dumps({"type": "text", "text": m.text}, ensure_ascii=False)),
                        )

                idle_seq = seq + 1
                idle_uid = deterministic_uuid(f"opencode-idle:{sid}", "idle")
                idle_mid = f"msg_{idle_uid.replace('-', '')[:24]}"
                conn.execute(
                    "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) "
                    "VALUES (?, ?, 'idle', ?, ?, ?, ?)",
                    (idle_mid, sid, idle_seq, updated_ms, updated_ms, json.dumps({"time": {"created": updated_ms}, "outcome": "succeeded"})),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO event_sequence (aggregate_id, seq, owner_id) VALUES (?, ?, NULL)",
                    (sid, idle_seq + 1),
                )

                existing_ids.add(sid)
                results.append(
                    ImportResult(
                        self.name,
                        s.source_harness,
                        s.session_id,
                        sid,
                        s.title,
                        "overwritten" if exists else "imported",
                        len(kept),
                        str(db_path),
                    )
                )

            if conn is not None:
                conn.commit()
        finally:
            if conn is not None:
                conn.close()
        return results

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        db_path = self._target_db_path(options.target)
        if db_path is not None:
            return self._import_to_sqlite(db_path, sessions, options)

        storage = self._storage_dir(options.target)
        results: list[ImportResult] = []
        for s in sessions:
            target_uid = deterministic_uuid(f"opencode:{s.source_harness}", s.session_id)
            sid = f"ses_{target_uid.replace('-', '')[:24]}"
            kept, _ = trim_messages(s.messages, options.max_messages)
            if not kept:
                continue
            proj_id = hashlib.sha1((s.cwd or str(Path.home())).encode("utf-8")).hexdigest()[:16]
            sess_file = storage / "session" / proj_id / f"{sid}.json"
            exists = sess_file.exists()
            if exists and not options.overwrite:
                results.append(ImportResult(self.name, s.source_harness, s.session_id, sid, s.title, "skipped_existing", len(kept), str(sess_file)))
                continue
            if options.dry_run:
                results.append(ImportResult(self.name, s.source_harness, s.session_id, sid, s.title, "dry_run", len(kept), str(sess_file)))
                continue

            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            sess_file.parent.mkdir(parents=True, exist_ok=True)
            sess_file.write_text(
                json.dumps(
                    {
                        "id": sid,
                        "projectID": proj_id,
                        "directory": s.cwd or str(Path.home()),
                        "title": s.title,
                        "time": {"created": now_ms, "updated": now_ms},
                    },
                    indent=2,
                    ensure_ascii=False,
                ) + "\n",
                encoding="utf-8",
            )
            msg_dir = storage / "message" / sid
            msg_dir.mkdir(parents=True, exist_ok=True)
            for idx, m in enumerate(kept):
                mid = f"msg_{idx:06d}"
                (msg_dir / f"{mid}.json").write_text(
                    json.dumps(
                        {
                            "id": mid,
                            "sessionID": sid,
                            "role": m.role,
                            "time": {"created": now_ms + idx},
                            "modelID": m.model or options.model or s.model,
                        },
                        indent=2,
                        ensure_ascii=False,
                    ) + "\n",
                    encoding="utf-8",
                )
                part_dir = storage / "part" / mid
                part_dir.mkdir(parents=True, exist_ok=True)
                (part_dir / "prt_000001.json").write_text(
                    json.dumps(
                        {"id": "prt_000001", "sessionID": sid, "messageID": mid, "type": "text", "text": m.text},
                        indent=2,
                        ensure_ascii=False,
                    ) + "\n",
                    encoding="utf-8",
                )
            results.append(
                ImportResult(
                    self.name,
                    s.source_harness,
                    s.session_id,
                    sid,
                    s.title,
                    "overwritten" if exists else "imported",
                    len(kept),
                    str(sess_file),
                )
            )
        return results
