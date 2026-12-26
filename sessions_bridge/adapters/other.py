from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..import_pipeline import (
    is_app_process_running,
    is_non_project_cwd,
    load_opencode_provider_info,
    prepare_sessions_for_target,
    remove_path,
    resolve_opencode_provider_and_model,
)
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
    DeleteOptions,
    DeleteResult,
    HarnessAdapter,
    HarnessStatus,
    ImportOptions,
    ImportResult,
    LoadOptions,
    deterministic_uuid,
    filter_sessions,
    find_binary,
)


DEFAULT_OPENCODE_DATA_DIR = Path.home() / ".local" / "share" / "opencode"
DEFAULT_OPENCODE_CONFIG_DIR = Path.home() / ".config" / "opencode"
DEFAULT_OPENCODE_STATE_DIR = Path.home() / ".local" / "state" / "opencode"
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
CREATE TABLE IF NOT EXISTS worktree (
    project_id TEXT NOT NULL,
    directory TEXT NOT NULL,
    strategy TEXT,
    time_created INTEGER NOT NULL,
    PRIMARY KEY (project_id, directory)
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


def _find_opencode_cli() -> Optional[str]:
    binary = find_binary("opencode")
    if binary:
        return binary
    cli_root = DEFAULT_OPENCODE_RUNE_DIR / "cli"
    if cli_root.exists():
        for candidate in sorted(cli_root.glob("*/opencode-cli"), reverse=True):
            if candidate.is_file():
                return str(candidate)
    return None


def _find_opencode_binary() -> Optional[str]:
    cli = _find_opencode_cli()
    if cli:
        return cli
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


@dataclasses.dataclass
class _ResolvedOpenCodeProject:
    project_id: str
    worktree: str
    directory: str
    subpath: str
    vcs: Optional[str]
    is_linked_worktree: bool = False


def _git_stdout(repo_dir: Path, args: list[str], timeout: float = 3.0) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return None


def _normalize_git_remote_for_id(url: str) -> Optional[str]:
    raw = (url or "").strip()
    if not raw:
        return None
    parsed = urllib.parse.urlparse(raw)
    host: Optional[str] = None
    path: Optional[str] = None
    if parsed.scheme and parsed.hostname:
        if parsed.scheme.lower() == "file":
            return None
        host = parsed.hostname
        path = parsed.path or ""
    else:
        m = re.match(r"^(?:[^@/:]+@)?([^/:]+):(.+)$", raw)
        if m:
            host = m.group(1)
            path = m.group(2)
    if not host or not path:
        return None
    cleaned = path.lstrip("/")
    cleaned = re.sub(r"\.git/?$", "", cleaned).rstrip("/")
    if not cleaned:
        return None
    return f"{host.lower()}/{cleaned}"


def _read_opencode_id_override(store_dir: Path) -> Optional[str]:
    id_file = store_dir / "opencode"
    if not id_file.is_file():
        return None
    try:
        val = id_file.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return None
    if not val or re.search(r"[\x00-\x1f\x7f]", val):
        return None
    return val


def _canonicalize_cwd(raw_cwd: str) -> str:
    expanded = os.path.normpath(os.path.expanduser(raw_cwd or str(Path.home())))
    try:
        if os.path.exists(expanded):
            return os.path.realpath(expanded)
    except Exception:
        pass
    # Even if leaf doesn't exist, resolve any symlinked parent prefix (e.g. /var -> /private/var)
    p = Path(expanded)
    missing_parts: list[str] = []
    cur = p
    while not cur.exists() and cur != cur.parent:
        missing_parts.append(cur.name)
        cur = cur.parent
    if cur.exists():
        try:
            base = Path(os.path.realpath(str(cur)))
            for part in reversed(missing_parts):
                base = base / part
            return str(base)
        except Exception:
            pass
    return expanded


def _resolve_opencode_project(cwd: str) -> _ResolvedOpenCodeProject:
    canon = _canonicalize_cwd(cwd)
    p = Path(canon)
    git_root: Optional[Path] = None
    hg_root: Optional[Path] = None

    cur = p
    while cur != cur.parent:
        if cur.is_dir() or cur == p:
            if (cur / ".git").exists():
                git_root = cur
                break
            if (cur / ".hg").is_dir():
                hg_root = cur
                break
        cur = cur.parent

    if git_root is not None:
        canon_repo = _canonicalize_cwd(str(git_root))
        git_dir_raw = _git_stdout(git_root, ["rev-parse", "--git-dir"])
        common_raw = _git_stdout(git_root, ["rev-parse", "--git-common-dir"])
        if git_dir_raw:
            gd_path = Path(git_dir_raw) if os.path.isabs(git_dir_raw) else git_root / git_dir_raw
            git_dir = _canonicalize_cwd(str(gd_path))
        else:
            git_dir = _canonicalize_cwd(str(git_root / ".git"))
        if common_raw:
            cd_path = Path(common_raw) if os.path.isabs(common_raw) else git_root / common_raw
            common_dir = _canonicalize_cwd(str(cd_path))
        else:
            common_dir = git_dir

        is_linked = git_dir != common_dir
        main_worktree = canon_repo
        if is_linked:
            wt_out = _git_stdout(git_root, ["worktree", "list", "--porcelain"])
            if wt_out:
                for line in wt_out.splitlines():
                    if line.startswith("worktree "):
                        main_worktree = _canonicalize_cwd(line[len("worktree "):].strip())
                        break

        proj_id: Optional[str] = None
        remote_url = _git_stdout(git_root, ["remote", "get-url", "origin"])
        if remote_url:
            norm_remote = _normalize_git_remote_for_id(remote_url)
            if norm_remote:
                proj_id = hashlib.sha1(f"git-remote:{norm_remote}".encode("utf-8")).hexdigest()
        if not proj_id:
            proj_id = _read_opencode_id_override(Path(common_dir))
        if not proj_id:
            roots_out = _git_stdout(git_root, ["rev-list", "--max-parents=0", "HEAD"])
            if roots_out:
                roots = sorted(r.strip() for r in roots_out.splitlines() if r.strip())
                if roots:
                    proj_id = roots[0]
        if not proj_id:
            proj_id = hashlib.sha1(f"directory:{main_worktree}".encode("utf-8")).hexdigest()

        subpath = ""
        if canon != main_worktree:
            try:
                rel = os.path.relpath(canon, main_worktree).replace("\\", "/")
                if rel != "." and not rel.startswith(".."):
                    subpath = rel
            except Exception:
                subpath = ""
        return _ResolvedOpenCodeProject(
            project_id=proj_id,
            worktree=main_worktree,
            directory=canon,
            subpath=subpath,
            vcs="git",
            is_linked_worktree=is_linked,
        )

    if hg_root is not None:
        canon_hg = _canonicalize_cwd(str(hg_root))
        proj_id = _read_opencode_id_override(hg_root / ".hg")
        if not proj_id:
            try:
                proc = subprocess.run(
                    ["hg", "log", "-r", "roots(all())", "-T", "{node}\n"],
                    cwd=str(hg_root),
                    env={**os.environ, "HGPLAIN": "1"},
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
                if proc.returncode == 0:
                    roots = sorted(r.strip() for r in proc.stdout.splitlines() if r.strip())
                    if roots:
                        proj_id = roots[0]
            except Exception:
                pass
        if not proj_id:
            proj_id = hashlib.sha1(f"directory:{canon_hg}".encode("utf-8")).hexdigest()
        subpath = ""
        if canon != canon_hg:
            try:
                rel = os.path.relpath(canon, canon_hg).replace("\\", "/")
                if rel != "." and not rel.startswith(".."):
                    subpath = rel
            except Exception:
                subpath = ""
        return _ResolvedOpenCodeProject(
            project_id=proj_id,
            worktree=canon_hg,
            directory=canon,
            subpath=subpath,
            vcs="hg",
            is_linked_worktree=False,
        )

    proj_id = hashlib.sha1(f"directory:{canon}".encode("utf-8")).hexdigest()
    return _ResolvedOpenCodeProject(
        project_id=proj_id,
        worktree=canon,
        directory=canon,
        subpath="",
        vcs=None,
        is_linked_worktree=False,
    )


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
            proj_wt = projects.get(str(s_row["project_id"] or ""), "")
            raw_dir = str(s_row["directory"] or "")
            if (
                proj_wt
                and not is_non_project_cwd(proj_wt)
                and (
                    not raw_dir
                    or is_non_project_cwd(raw_dir)
                    or "/.t3/worktrees/" in raw_dir
                    or "/.codex/worktrees/" in raw_dir
                )
            ):
                cwd = proj_wt
            else:
                cwd = raw_dir or proj_wt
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
                            if not isinstance(item, dict):
                                continue
                            itype = item.get("type")
                            if itype == "text" and item.get("text"):
                                texts.append(str(item["text"]))
                            elif itype == "reasoning" and options.include_reasoning and item.get("text"):
                                rtxt = str(item["text"]).strip()
                                if rtxt and rtxt not in reasoning_items:
                                    reasoning_items.append(rtxt)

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

    def _discover_live_service(self) -> Optional[tuple[str, str, set[str]]]:
        svc_file = DEFAULT_OPENCODE_STATE_DIR / "service.json"
        if not svc_file.exists():
            return None
        try:
            svc = json.loads(svc_file.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return None
        if not isinstance(svc, dict):
            return None
        url = str(svc.get("url") or "").rstrip("/")
        pw = str(svc.get("password") or "")
        if not url:
            return None
        auth = base64.b64encode(f"opencode:{pw}".encode("utf-8")).decode("ascii")
        headers = {"Authorization": f"Basic {auth}"}
        live_connected: set[str] = {"opencode"}
        try:
            req = urllib.request.Request(f"{url}/api/provider", headers=headers)
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                if resp.status != 200:
                    return None
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                pdata = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(pdata, list):
                    for item in pdata:
                        if isinstance(item, dict) and item.get("id"):
                            live_connected.add(str(item["id"]).strip().lower())
            return url, auth, live_connected
        except Exception:
            return None

    def _live_import_session(
        self,
        *,
        url: str,
        auth: str,
        prep: Any,
        resolved: _ResolvedOpenCodeProject,
        provider_id: str,
        model_id: str,
        exists: bool,
        now_ms: int,
    ) -> bool:
        headers = {
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/json",
        }
        sid = prep.target_id
        if exists:
            del_req = urllib.request.Request(
                f"{url}/api/session/{urllib.parse.quote(sid, safe='')}",
                headers=headers,
                method="DELETE",
            )
            try:
                urllib.request.urlopen(del_req, timeout=5.0).close()
            except urllib.error.HTTPError as err:
                if err.code != 404:
                    return False
            except Exception:
                return False

        created_ms = _iso_to_ms(prep.created_at, now_ms)
        updated_ms = max(created_ms, _iso_to_ms(prep.updated_at, now_ms))
        msgs_payload: list[dict[str, Any]] = []
        for idx, m in enumerate(prep.messages):
            m_ms = _iso_to_ms(m.timestamp, created_ms + idx)
            msg_uid = deterministic_uuid(f"opencode-msg:{sid}", f"{idx}:{m.role}")
            mid = f"msg_{msg_uid.replace('-', '')[:24]}"
            if m.role == "user":
                msgs_payload.append(
                    {
                        "id": mid,
                        "type": "user",
                        "text": m.text,
                        "time": {"created": m_ms},
                        "metadata": {
                            "agent": "build",
                            "model": {"providerID": provider_id, "modelID": model_id},
                        },
                    }
                )
            else:
                content_items: list[dict[str, Any]] = []
                if m.reasoning:
                    rtxt = "\n\n".join(m.reasoning).strip()
                    if rtxt:
                        content_items.append({"type": "reasoning", "text": rtxt})
                content_items.append({"type": "text", "text": m.text})
                msgs_payload.append(
                    {
                        "id": mid,
                        "type": "assistant",
                        "agent": "build",
                        "model": {"id": model_id, "providerID": provider_id, "variant": "default"},
                        "time": {"created": m_ms, "completed": m_ms},
                        "content": content_items,
                        "finish": "stop",
                        "rawFinish": "stop",
                        "cost": 0,
                        "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                    }
                )

        body = {
            "info": {
                "id": sid,
                "projectID": resolved.project_id,
                "agent": "build",
                "model": {"id": model_id, "providerID": provider_id, "variant": "default"},
                "cost": 0,
                "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                "outcome": "succeeded",
                "time": {
                    "created": created_ms,
                    "updated": updated_ms,
                    "busy": created_ms,
                    "idle": updated_ms,
                    "viewed": updated_ms,
                },
                "title": prep.title,
                "permissions": [],
                "location": {"directory": resolved.directory},
            },
            "messages": msgs_payload,
            "location": {"directory": resolved.directory},
        }
        req = urllib.request.Request(
            f"{url}/api/experimental/session/import",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return 200 <= resp.status < 300
        except Exception:
            return False

    def _prune_legacy_wrong_project_rows(self, db_path: Path, resolved: _ResolvedOpenCodeProject) -> None:
        legacy_hashes = {
            hashlib.sha1(resolved.worktree.encode("utf-8")).hexdigest(),
            hashlib.sha1(resolved.directory.encode("utf-8")).hexdigest(),
        }
        legacy_hashes.discard(resolved.project_id)
        if not legacy_hashes or not db_path.exists():
            return
        try:
            conn = sqlite3.connect(str(db_path), timeout=5.0)
            try:
                for wrong_id in legacy_hashes:
                    cnt_row = conn.execute(
                        "SELECT COUNT(*) FROM session_v2 WHERE project_id = ?",
                        (wrong_id,),
                    ).fetchone()
                    if cnt_row and int(cnt_row[0]) == 0:
                        conn.execute("DELETE FROM worktree WHERE project_id = ?", (wrong_id,))
                        conn.execute("DELETE FROM project WHERE id = ?", (wrong_id,))
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass

    def _existing_session_needs_repair(
        self,
        existing_row: tuple[str, str],
        expected_project_id: str,
        connected_providers: set[str],
        explicit_model: bool = False,
    ) -> bool:
        cur_proj_id, cur_model_raw = existing_row
        if cur_proj_id != expected_project_id:
            return True
        cur_model_obj = _json_loads(cur_model_raw, {})
        if not isinstance(cur_model_obj, dict) or not cur_model_obj.get("id"):
            return True
        cur_prov = str(cur_model_obj.get("providerID") or "").strip().lower()
        cur_mid = str(cur_model_obj.get("id") or "").strip().lower()
        if cur_prov == "antigravity" or not cur_prov:
            return True
        if not explicit_model and cur_prov not in connected_providers:
            return True
        if cur_mid.startswith(("gemini-4-", "gpt-6-", "claude-opus-5", "claude-sonnet-5")):
            return True
        return False

    def _maybe_bootstrap_opencode_db(self, db_path: Path) -> None:
        if db_path.exists() or db_path.parent.name != "opencode":
            return
        cli = _find_opencode_cli()
        if not cli:
            return
        data_home = db_path.parent.parent
        state_dir = data_home / ".bootstrap_state"
        config_dir = data_home / ".bootstrap_config"
        cache_dir = data_home / ".bootstrap_cache"
        try:
            data_home.mkdir(parents=True, exist_ok=True)
            env = {
                **os.environ,
                "XDG_DATA_HOME": str(data_home),
                "XDG_STATE_HOME": str(state_dir),
                "XDG_CONFIG_HOME": str(config_dir),
                "XDG_CACHE_HOME": str(cache_dir),
            }
            subprocess.run(
                [cli, "session", "list", "--standalone", "--format", "json"],
                cwd=str(data_home),
                env=env,
                capture_output=True,
                text=True,
                timeout=15.0,
            )
        except Exception:
            pass

    def _register_desktop_projects(
        self,
        rune_db_path: Path,
        projects: list[tuple[str, str, int]],
        *,
        preferred_directory: Optional[str] = None,
        check_running: bool = True,
    ) -> tuple[set[str], bool]:
        """Ensure imported OpenCode project IDs are visible in OpenCode Desktop's sidebar."""
        if not projects or not rune_db_path.exists():
            return set(), False
        if check_running and is_app_process_running(("OpenCode",)):
            return set(), True

        unique_projects: dict[str, tuple[str, int]] = {}
        for pid, worktree, ts_ms in projects:
            if not pid:
                continue
            prev = unique_projects.get(pid)
            if prev is None or ts_ms > prev[1]:
                unique_projects[pid] = (worktree, ts_ms)
        if not unique_projects:
            return set(), False

        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        newly_registered: set[str] = set()
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(str(rune_db_path), timeout=2.0)
            conn.execute("PRAGMA busy_timeout = 2000")
            tables = _table_names(conn)
            if "state" not in tables:
                return set(), False

            changed = False
            row = conn.execute(
                "SELECT value FROM state WHERE name = 'opencode.global.dat' AND key = 'server'"
            ).fetchone()
            srv = _json_loads(row[0], {}) if row else {}
            if not isinstance(srv, dict):
                srv = {}

            hidden = srv.get("hidden")
            if not isinstance(hidden, dict):
                hidden = {}
                srv["hidden"] = hidden
            used = srv.get("usedProjectIDs")
            if not isinstance(used, dict):
                used = {}
                srv["usedProjectIDs"] = used
            local_used = used.get("local")
            if not isinstance(local_used, list):
                local_used = []
                used["local"] = local_used
            closed = srv.get("closedProjectIDs")
            if not isinstance(closed, dict):
                closed = {}
                srv["closedProjectIDs"] = closed
            local_closed = closed.get("local")
            if not isinstance(local_closed, list):
                local_closed = []
                closed["local"] = local_closed

            for pid in unique_projects:
                if pid not in local_used:
                    local_used.append(pid)
                    newly_registered.add(pid)
                    changed = True
                if pid in local_closed:
                    closed["local"] = [x for x in local_closed if x != pid]
                    local_closed = closed["local"]
                    changed = True
                local_hidden = hidden.get("local")
                if isinstance(local_hidden, list) and pid in local_hidden:
                    hidden["local"] = [x for x in local_hidden if x != pid]
                    changed = True
                elif isinstance(local_hidden, dict) and pid in local_hidden:
                    del local_hidden[pid]
                    changed = True
                if pid in hidden:
                    del hidden[pid]
                    changed = True

            if changed:
                conn.execute(
                    "INSERT INTO state (name, key, value, updated_at) VALUES ('opencode.global.dat', 'server', ?, ?) "
                    "ON CONFLICT (name, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (json.dumps(srv, ensure_ascii=False, separators=(",", ":")), now_ms),
                )

            # Update cached project list so sidebar & quick-launch know about new projects immediately
            ll_row = conn.execute(
                "SELECT value FROM state WHERE name = 'opencode.global.dat' AND key = 'rune.launch.list'"
            ).fetchone()
            if ll_row and ll_row[0]:
                ll_obj = _json_loads(ll_row[0], None)
                if isinstance(ll_obj, dict) and isinstance(ll_obj.get("projects"), list):
                    ll_changed = False
                    by_id = {
                        str(p.get("id")): p
                        for p in ll_obj["projects"]
                        if isinstance(p, dict) and p.get("id")
                    }
                    for pid, (wt, ts_ms) in unique_projects.items():
                        if pid in by_id:
                            t_obj = by_id[pid].get("time")
                            if isinstance(t_obj, dict) and int(t_obj.get("active") or 0) < ts_ms:
                                t_obj["active"] = ts_ms
                                ll_changed = True
                        elif wt:
                            ll_obj["projects"].insert(
                                0,
                                {
                                    "id": pid,
                                    "worktree": wt,
                                    "time": {"active": max(ts_ms, now_ms)},
                                    "icon": {"url": "", "override": "", "color": ""},
                                    "sandboxes": [],
                                    "commands": {"start": ""},
                                },
                            )
                            ll_changed = True
                    if ll_changed:
                        changed = True
                        conn.execute(
                            "INSERT INTO state (name, key, value, updated_at) VALUES ('opencode.global.dat', 'rune.launch.list', ?, ?) "
                            "ON CONFLICT (name, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                            (json.dumps(ll_obj, ensure_ascii=False, separators=(",", ":")), now_ms),
                        )

            # Select the newly imported project directory on Home screen so sessions are immediately shown
            if preferred_directory and os.path.isdir(preferred_directory):
                lay_row = conn.execute(
                    "SELECT value FROM state WHERE name = 'opencode.global.dat' AND key = 'layout'"
                ).fetchone()
                lay_obj = _json_loads(lay_row[0], {}) if lay_row else {}
                if not isinstance(lay_obj, dict):
                    lay_obj = {}
                home_obj = lay_obj.get("home")
                if not isinstance(home_obj, dict):
                    home_obj = {}
                    lay_obj["home"] = home_obj
                sel_obj = home_obj.get("selection")
                if not isinstance(sel_obj, dict):
                    sel_obj = {}
                    home_obj["selection"] = sel_obj
                if sel_obj.get("directory") != preferred_directory or not sel_obj.get("server"):
                    sel_obj["server"] = sel_obj.get("server") or "sidecar"
                    sel_obj["directory"] = preferred_directory
                    changed = True
                    conn.execute(
                        "INSERT INTO state (name, key, value, updated_at) VALUES ('opencode.global.dat', 'layout', ?, ?) "
                        "ON CONFLICT (name, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (json.dumps(lay_obj, ensure_ascii=False, separators=(",", ":")), now_ms),
                    )

            if changed:
                # Clear RNB2 boot snapshot & journal so OpenCode Desktop reloads updated state on launch
                for tbl in ("boot", "journal", "journal_meta"):
                    if tbl in tables:
                        conn.execute(f"DELETE FROM {tbl}")
                conn.commit()
            return newly_registered, False
        except sqlite3.OperationalError:
            return set(), True
        except Exception:
            return set(), False
        finally:
            if conn is not None:
                conn.close()

    def _import_to_sqlite(self, db_path: Path, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        results: list[ImportResult] = []
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        prepared = prepare_sessions_for_target(sessions, self.name, options)

        connected_providers, default_pair = load_opencode_provider_info()
        is_default_target = db_path == (DEFAULT_OPENCODE_DATA_DIR / "opencode.db") and options.target is None
        live_svc = self._discover_live_service() if (is_default_target and not options.dry_run) else None
        if live_svc is not None:
            connected_providers = connected_providers | live_svc[2]

        desktop_projects_to_register: list[tuple[str, str, int]] = []
        preferred_dir: Optional[str] = None
        preferred_ts: int = -1

        existing_rows: dict[str, tuple[str, str]] = {}
        if db_path.exists():
            try:
                ro = _open_ro_sqlite(db_path)
                try:
                    if "session_v2" in _table_names(ro):
                        for r in ro.execute("SELECT id, project_id, model FROM session_v2"):
                            existing_rows[str(r["id"])] = (
                                str(r["project_id"] or ""),
                                str(r["model"] or ""),
                            )
                finally:
                    ro.close()
            except Exception:
                existing_rows = {}

        conn: Optional[sqlite3.Connection] = None
        try:
            for prep in prepared:
                sid = prep.target_id
                kept = prep.messages
                resolved = _resolve_opencode_project(prep.cwd)
                if not options.dry_run and not is_non_project_cwd(resolved.worktree):
                    desktop_projects_to_register.append((resolved.project_id, resolved.worktree, _iso_to_ms(prep.updated_at, now_ms)))
                provider_id, model_id = resolve_opencode_provider_and_model(
                    prep.source,
                    options,
                    connected_providers=connected_providers,
                    default_pair=default_pair,
                )

                existing = existing_rows.get(sid)
                exists = existing is not None
                needs_repair = (
                    self._existing_session_needs_repair(
                        existing,
                        resolved.project_id,
                        connected_providers,
                        explicit_model=bool((options.model or "").strip() and (options.model or "").strip().lower() != "default"),
                    )
                    if existing is not None
                    else False
                )

                if exists and not options.overwrite and not needs_repair:
                    results.append(ImportResult(self.name, prep.source_harness, prep.session_id, sid, prep.title, "skipped_existing", len(kept), str(db_path)))
                    continue
                if options.dry_run:
                    results.append(ImportResult(self.name, prep.source_harness, prep.session_id, sid, prep.title, "dry_run", len(kept), str(db_path)))
                    continue

                ts_val = _iso_to_ms(prep.updated_at, now_ms)
                if (
                    not is_non_project_cwd(resolved.worktree)
                    and os.path.isdir(resolved.worktree)
                    and ts_val >= preferred_ts
                ):
                    preferred_ts = ts_val
                    preferred_dir = resolved.worktree

                if live_svc is not None and os.path.isdir(resolved.directory):
                    if self._live_import_session(
                        url=live_svc[0],
                        auth=live_svc[1],
                        prep=prep,
                        resolved=resolved,
                        provider_id=provider_id,
                        model_id=model_id,
                        exists=exists,
                        now_ms=now_ms,
                    ):
                        self._prune_legacy_wrong_project_rows(db_path, resolved)
                        existing_rows[sid] = (
                            resolved.project_id,
                            json.dumps({"id": model_id, "providerID": provider_id, "variant": "default"}, ensure_ascii=False),
                        )
                        results.append(
                            ImportResult(
                                self.name,
                                prep.source_harness,
                                prep.session_id,
                                sid,
                                prep.title,
                                "overwritten" if exists else "imported",
                                len(kept),
                                str(db_path),
                            )
                        )
                        continue

                if conn is None:
                    self._maybe_bootstrap_opencode_db(db_path)
                    db_existed_before_open = db_path.exists()
                    db_path.parent.mkdir(parents=True, exist_ok=True)
                    conn = sqlite3.connect(str(db_path), timeout=10.0)
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA foreign_keys=OFF")
                    if not db_existed_before_open or "session_v2" not in _table_names(conn):
                        conn.executescript(_OPENCODE_MINIMAL_SCHEMA)

                proj_id = resolved.project_id
                proj_row = conn.execute("SELECT id FROM project WHERE id = ? LIMIT 1", (proj_id,)).fetchone()
                if proj_row:
                    conn.execute("UPDATE project SET time_active = MAX(time_active, ?) WHERE id = ?", (now_ms, proj_id))
                else:
                    conn.execute(
                        "INSERT OR IGNORE INTO project "
                        "(id, worktree, vcs, name, time_created, time_updated, time_active, sandboxes) "
                        "VALUES (?, ?, ?, NULL, ?, ?, ?, '[]')",
                        (proj_id, resolved.worktree, resolved.vcs, now_ms, now_ms, now_ms),
                    )

                if resolved.vcs is not None:
                    conn.execute(
                        "INSERT OR IGNORE INTO worktree (project_id, directory, strategy, time_created) "
                        "VALUES (?, ?, ?, ?)",
                        (proj_id, resolved.worktree, "git" if resolved.is_linked_worktree else None, now_ms),
                    )

                if exists:
                    conn.execute("DELETE FROM session_part WHERE session_id = ?", (sid,))
                    conn.execute("DELETE FROM session_message WHERE session_id = ?", (sid,))
                    conn.execute("DELETE FROM event_sequence WHERE aggregate_id = ?", (sid,))
                    conn.execute("DELETE FROM session_v2 WHERE id = ?", (sid,))

                created_ms = _iso_to_ms(prep.created_at, now_ms)
                updated_ms = max(created_ms, _iso_to_ms(prep.updated_at, now_ms))
                model_json = json.dumps({"id": model_id, "providerID": provider_id, "variant": "default"}, ensure_ascii=False)
                slug_base = re.sub(r"[^a-z0-9]+", "-", (prep.title or "imported").lower()).strip("-")[:20] or "imported"
                slug = f"{slug_base}-{sid[4:10]}"

                conn.execute(
                    "INSERT INTO session_v2 "
                    "(id, project_id, slug, directory, path, title, version, permission, agent, model, "
                    "cost, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write, "
                    "time_created, time_updated, time_busy, time_idle, time_viewed, idle_outcome, resume_attempts, doorbell) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, '[]', 'build', ?, 0.0, 0, 0, 0, 0, 0, ?, ?, ?, ?, ?, 'succeeded', 0, 0)",
                    (
                        sid,
                        proj_id,
                        slug,
                        resolved.directory,
                        resolved.subpath,
                        prep.title,
                        prep.source.cli_version or "2.6.7",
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
                    msg_model = model_id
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

                for legacy_hash in (
                    hashlib.sha1(resolved.worktree.encode("utf-8")).hexdigest(),
                    hashlib.sha1(resolved.directory.encode("utf-8")).hexdigest(),
                ):
                    if legacy_hash != proj_id:
                        cnt_row = conn.execute(
                            "SELECT COUNT(*) FROM session_v2 WHERE project_id = ?",
                            (legacy_hash,),
                        ).fetchone()
                        if cnt_row and int(cnt_row[0]) == 0:
                            conn.execute("DELETE FROM worktree WHERE project_id = ?", (legacy_hash,))
                            conn.execute("DELETE FROM project WHERE id = ?", (legacy_hash,))

                existing_rows[sid] = (proj_id, model_json)
                results.append(
                    ImportResult(
                        self.name,
                        prep.source_harness,
                        prep.session_id,
                        sid,
                        prep.title,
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

        if is_default_target and not options.dry_run and desktop_projects_to_register:
            if preferred_dir is None:
                # If all processed sessions were skipped_existing, still select latest worktree if registering a new project
                for _pid, wt, ts_val in desktop_projects_to_register:
                    if wt and os.path.isdir(wt) and ts_val >= preferred_ts:
                        preferred_ts = ts_val
                        preferred_dir = wt
            newly_reg, desktop_running = self._register_desktop_projects(
                DEFAULT_OPENCODE_RUNE_DIR / "opencode.sqlite",
                desktop_projects_to_register,
                preferred_directory=preferred_dir,
            )
            if desktop_running:
                for res in results:
                    if res.status != "dry_run":
                        res.detail += " (OpenCode is open — quit & reopen OpenCode if project doesn't appear in sidebar)"
            elif newly_reg:
                for res in results:
                    if res.status != "dry_run":
                        res.detail += " (project registered in OpenCode sidebar)"

        return results

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        db_path = self._target_db_path(options.target)
        if db_path is not None:
            return self._import_to_sqlite(db_path, sessions, options)

        storage = self._storage_dir(options.target)
        prepared = prepare_sessions_for_target(sessions, self.name, options)
        results: list[ImportResult] = []
        for prep in prepared:
            sid = prep.target_id
            kept = prep.messages
            proj_id = hashlib.sha1(prep.cwd.encode("utf-8")).hexdigest()[:16]
            sess_file = storage / "session" / proj_id / f"{sid}.json"
            exists = sess_file.exists()
            if exists and not options.overwrite:
                results.append(ImportResult(self.name, prep.source_harness, prep.session_id, sid, prep.title, "skipped_existing", len(kept), str(sess_file)))
                continue
            if options.dry_run:
                results.append(ImportResult(self.name, prep.source_harness, prep.session_id, sid, prep.title, "dry_run", len(kept), str(sess_file)))
                continue

            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            sess_file.parent.mkdir(parents=True, exist_ok=True)
            sess_file.write_text(
                json.dumps(
                    {
                        "id": sid,
                        "projectID": proj_id,
                        "directory": prep.cwd,
                        "title": prep.title,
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
                            "modelID": m.model or prep.target_model,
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
                    prep.source_harness,
                    prep.session_id,
                    sid,
                    prep.title,
                    "overwritten" if exists else "imported",
                    len(kept),
                    str(sess_file),
                )
            )
        return results

    def delete_sessions(self, sessions: list[Session], options: DeleteOptions) -> list[DeleteResult]:
        db_path = self._db_path(options.target)
        storage = self._storage_dir(options.target) if (options.target is None or options.target.is_dir()) else None

        db_existing: set[str] = set()
        if db_path and db_path.exists():
            try:
                conn = _open_ro_sqlite(db_path)
                try:
                    tables = _table_names(conn)
                    for s in sessions:
                        sid = s.session_id
                        found = False
                        if "session_v2" in tables:
                            found = bool(conn.execute("SELECT 1 FROM session_v2 WHERE id = ?", (sid,)).fetchone())
                        if not found and "session" in tables:
                            found = bool(conn.execute("SELECT 1 FROM session WHERE id = ?", (sid,)).fetchone())
                        if found:
                            db_existing.add(sid)
                finally:
                    conn.close()
            except Exception:
                pass

        results: list[DeleteResult] = []
        results_by_sid: dict[str, list[DeleteResult]] = {}
        db_ids_to_delete: set[str] = set()

        for s in sessions:
            sid = s.session_id
            file_targets: list[Path] = []
            seen: set[Path] = set()

            def _add(p: Path) -> None:
                if not p.exists():
                    return
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    file_targets.append(p)

            if storage and storage.exists():
                sess_root = storage / "session"
                if sess_root.exists():
                    for p in sess_root.rglob(f"{sid}.json"):
                        _add(p)
                msg_dir = storage / "message" / sid
                if msg_dir.exists():
                    for mf in msg_dir.glob("*.json"):
                        part_dir = storage / "part" / mf.stem
                        if part_dir.exists():
                            _add(part_dir)
                    _add(msg_dir)

            in_db = sid in db_existing
            if not in_db and not file_targets:
                results.append(
                    DeleteResult(
                        harness=self.name,
                        session_id=sid,
                        title=s.title,
                        status="not_found",
                        detail=str(db_path or storage or DEFAULT_OPENCODE_DATA_DIR),
                    )
                )
                continue

            if options.dry_run:
                removed_paths = [str(p) for p in file_targets]
                detail_parts = list(removed_paths)
                if in_db and db_path:
                    detail_parts.insert(0, str(db_path))
                results.append(
                    DeleteResult(
                        harness=self.name,
                        session_id=sid,
                        title=s.title,
                        status="dry_run",
                        detail=", ".join(detail_parts),
                        removed_paths=removed_paths,
                    )
                )
                continue

            removed_paths = []
            detail_parts = []
            modes: set[str] = set()
            errs: list[str] = []
            if in_db and db_path:
                db_ids_to_delete.add(sid)
                detail_parts.append(str(db_path))
            for p in file_targets:
                try:
                    ok, mode = remove_path(p, permanent=options.permanent, trash_dir=options.trash_dir)
                    if ok:
                        removed_paths.append(str(p))
                        detail_parts.append(str(p))
                        modes.add(mode)
                except Exception as exc:
                    errs.append(f"{p}: {exc}")

            if errs:
                res = DeleteResult(
                    harness=self.name,
                    session_id=sid,
                    title=s.title,
                    status="error",
                    detail=", ".join(detail_parts),
                    removed_paths=removed_paths,
                    error="; ".join(errs),
                )
            else:
                status = "trashed" if "trashed" in modes else "deleted"
                res = DeleteResult(
                    harness=self.name,
                    session_id=sid,
                    title=s.title,
                    status=status,
                    detail=", ".join(detail_parts),
                    removed_paths=removed_paths,
                )
            results.append(res)
            results_by_sid.setdefault(sid, []).append(res)

        if db_ids_to_delete and db_path and db_path.exists():
            try:
                if options.backup:
                    from .t3 import backup_sqlite_db
                    backup_sqlite_db(db_path)
                conn = sqlite3.connect(str(db_path), timeout=30.0)
                conn.execute("PRAGMA busy_timeout = 10000")
                try:
                    tables = _table_names(conn)
                    with conn:
                        for sid in db_ids_to_delete:
                            if "session_part" in tables:
                                conn.execute("DELETE FROM session_part WHERE session_id = ?", (sid,))
                            if "session_message" in tables:
                                conn.execute("DELETE FROM session_message WHERE session_id = ?", (sid,))
                            if "session_v2" in tables:
                                conn.execute("DELETE FROM session_v2 WHERE id = ?", (sid,))
                            if "event_sequence" in tables:
                                conn.execute("DELETE FROM event_sequence WHERE aggregate_id = ?", (sid,))
                            if "part" in tables:
                                conn.execute("DELETE FROM part WHERE session_id = ?", (sid,))
                            if "message" in tables:
                                conn.execute("DELETE FROM message WHERE session_id = ?", (sid,))
                            if "session" in tables:
                                conn.execute("DELETE FROM session WHERE id = ?", (sid,))
                finally:
                    conn.close()
            except Exception as exc:
                err_msg = f"Failed to clean {db_path.name}: {exc}"
                for sid in db_ids_to_delete:
                    for res in results_by_sid.get(sid, []):
                        res.status = "error"
                        res.error = f"{res.error}; {err_msg}" if res.error else err_msg

        return results
