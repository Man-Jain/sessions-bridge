from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..import_pipeline import (
    atomic_write_text,
    is_non_project_cwd,
    prepare_sessions_for_target,
    remove_path,
    resolve_project_workspace_root,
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
    filter_sessions,
    find_binary,
)


DEFAULT_CURSOR_DIR = Path.home() / ".cursor"
DEFAULT_CURSOR_PROJECTS_DIR = DEFAULT_CURSOR_DIR / "projects"
DEFAULT_GROK_DAEMON_DIR = Path.home() / ".grok" / "agent-host-daemon"
DEFAULT_GROK_DAEMON_SESSIONS = DEFAULT_GROK_DAEMON_DIR / "sessions"
DEFAULT_MOLTEN_SIDEBAR_STATE = (
    Path.home() / "Library" / "Application Support" / "Cursor" / "molten" / "sidebar-state.json"
)


def encode_cursor_project_slug(cwd: str) -> str:
    norm = os.path.normpath(cwd) if cwd else str(Path.home())
    return norm.lstrip("/\\").replace("\\", "/").replace("/", "-").replace(":", "-")


def decode_cursor_project_slug(slug: str) -> str:
    parts = slug.split("-")
    cur = Path("/")
    i = 0
    while i < len(parts):
        matched = False
        for end in range(len(parts), i, -1):
            candidate = cur / "-".join(parts[i:end])
            if candidate.exists():
                cur = candidate
                i = end
                matched = True
                break
        if not matched:
            cur = cur / parts[i]
            i += 1
    return str(cur)


def _pb_varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_field_bytes(field_no: int, data: bytes) -> bytes:
    return _pb_varint((field_no << 3) | 2) + _pb_varint(len(data)) + data


def _pb_field_str(field_no: int, text: str) -> bytes:
    return _pb_field_bytes(field_no, text.encode("utf-8"))


def _pb_field_varint(field_no: int, val: int) -> bytes:
    return _pb_varint((field_no << 3) | 0) + _pb_varint(val)


def _pb_read_varint(data: bytes, idx: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while idx < len(data):
        b = data[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, idx
        shift += 7
    raise ValueError("Truncated protobuf varint")


def _pb_decode_repeated_bytes(data: bytes, target_field: int) -> list[bytes]:
    results: list[bytes] = []
    idx = 0
    while idx < len(data):
        tag, idx = _pb_read_varint(data, idx)
        field_no = tag >> 3
        wt = tag & 0x7
        if wt == 0:
            _, idx = _pb_read_varint(data, idx)
        elif wt == 1:
            idx += 8
        elif wt == 2:
            ln, idx = _pb_read_varint(data, idx)
            chunk = data[idx : idx + ln]
            idx += ln
            if field_no == target_field:
                results.append(chunk)
        elif wt == 5:
            idx += 4
        else:
            break
    return results


def _iso_to_ms(ts: str) -> int:
    try:
        s = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except Exception:
        return int(datetime.now(timezone.utc).timestamp() * 1000)


def _load_grok_daemon_meta(sessions_dir: Path = DEFAULT_GROK_DAEMON_SESSIONS) -> dict[str, dict]:
    meta: dict[str, dict] = {}
    if not sessions_dir.exists():
        return meta
    for mfile in sessions_dir.glob("*/meta.json"):
        try:
            d = json.loads(mfile.read_text(encoding="utf-8", errors="replace"))
            sid = d.get("sessionId") or mfile.parent.name
            meta[str(sid)] = d
        except Exception:
            continue
    return meta


def parse_grok_daemon_session(
    session_dir: Path,
    *,
    options: LoadOptions,
) -> Optional[Session]:
    db_path = session_dir / "session.sqlite"
    if not db_path.exists():
        return None
    meta_path = session_dir / "meta.json"
    dmeta: dict = {}
    if meta_path.exists():
        try:
            dmeta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            dmeta = {}

    sid = str(dmeta.get("sessionId") or session_dir.name)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    try:
        item_map = dict(conn.execute("SELECT key, value FROM ItemTable").fetchall())
        manifest: dict = {}
        listing: dict = {}
        try:
            if "agentHost:sessionManifest" in item_map:
                manifest = json.loads(item_map["agentHost:sessionManifest"])
        except Exception:
            pass
        try:
            if "agentHost:listingProjection" in item_map:
                listing = json.loads(item_map["agentHost:listingProjection"])
        except Exception:
            pass

        prompt_hashes: list[bytes] = []
        root_workspace_uri = ""
        if manifest.get("manifestVersion") == 2:
            rows = conn.execute(
                "SELECT value FROM cursorDiskKV WHERE key LIKE 'agentHost:prompt:%' ORDER BY key ASC"
            ).fetchall()
            prompt_hashes = [bytes(r[0]) for r in rows if r[0]]
        elif manifest.get("latestRootBlobIdHex"):
            root_row = conn.execute(
                "SELECT value FROM cursorDiskKV WHERE key = ?",
                (f"agentKv:blob:{manifest['latestRootBlobIdHex']}",),
            ).fetchone()
            if root_row and root_row[0]:
                root_bytes = bytes(root_row[0])
                prompt_hashes = _pb_decode_repeated_bytes(root_bytes, 1)
                ws_chunks = _pb_decode_repeated_bytes(root_bytes, 9)
                if ws_chunks:
                    try:
                        root_workspace_uri = ws_chunks[0].decode("utf-8", errors="replace").strip()
                    except Exception:
                        root_workspace_uri = ""

        messages: list[ChatMessage] = []
        pending_tools: list[ToolEvent] = []
        for hbytes in prompt_hashes:
            bkey = f"agentKv:blob:{hbytes.hex()}"
            brow = conn.execute("SELECT value FROM cursorDiskKV WHERE key = ?", (bkey,)).fetchone()
            if not brow or not brow[0]:
                continue
            try:
                msg_obj = json.loads(bytes(brow[0]).decode("utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(msg_obj, dict):
                continue

            role = str(msg_obj.get("role") or "")
            content = msg_obj.get("content")
            if role == "tool":
                if options.include_tools and isinstance(content, list):
                    for blk in content:
                        if not isinstance(blk, dict):
                            continue
                        if blk.get("type") == "tool-result":
                            res = blk.get("result")
                            res_txt = res if isinstance(res, str) else json.dumps(res or "", ensure_ascii=False)
                            pending_tools.append(
                                ToolEvent(
                                    kind="output",
                                    name=str(blk.get("toolName") or "tool"),
                                    call_id=str(blk.get("toolCallId") or ""),
                                    content=res_txt,
                                )
                            )
                continue

            if role == "system" and not options.include_developer:
                continue
            if role not in ("user", "assistant", "system", "developer"):
                continue

            texts: list[str] = []
            reasoning: list[str] = []
            tools: list[ToolEvent] = []
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text":
                        t = blk.get("text")
                        if isinstance(t, str) and t:
                            texts.append(t)
                    elif btype == "reasoning" and options.include_reasoning:
                        t = blk.get("text")
                        if isinstance(t, str) and t:
                            reasoning.append(t)
                    elif btype == "tool-call" and options.include_tools:
                        args = blk.get("args")
                        arg_txt = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)
                        tools.append(
                            ToolEvent(
                                kind="call",
                                name=str(blk.get("toolName") or "tool"),
                                call_id=str(blk.get("toolCallId") or ""),
                                content=arg_txt,
                            )
                        )

            raw_text = "\n".join(texts).strip()
            text = (
                raw_text
                if options.keep_boilerplate
                else strip_harness_boilerplate(raw_text, "cursor")
            )
            if role == "assistant" and pending_tools:
                tools = pending_tools + tools
                pending_tools = []

            if not text and not tools and not reasoning:
                continue
            messages.append(
                ChatMessage(
                    role=role,
                    text=text,
                    raw_text=raw_text,
                    tools=tools,
                    reasoning=reasoning,
                )
            )

        if pending_tools and options.include_tools:
            messages.append(
                ChatMessage(
                    role="assistant",
                    text="(tool results)",
                    tools=pending_tools,
                )
            )
    finally:
        conn.close()

    if not messages:
        return None

    st = db_path.stat()
    created_at = (
        normalize_iso_timestamp(dmeta.get("createdAtMs") or manifest.get("createdAtMs"))
        or normalize_iso_timestamp(st.st_ctime)
    )
    updated_at = (
        normalize_iso_timestamp(dmeta.get("updatedAtMs") or listing.get("updatedAtMs"))
        or normalize_iso_timestamp(st.st_mtime)
    )
    cwd = ""
    wpaths = dmeta.get("workspacePaths")
    if isinstance(wpaths, list) and wpaths:
        cwd = str(wpaths[0])
    if not cwd:
        data_db = session_dir.parent.parent / "data.sqlite"
        if data_db.exists():
            try:
                dconn = sqlite3.connect(f"file:{data_db}?mode=ro", uri=True, timeout=5.0)
                erow = dconn.execute(
                    "SELECT value FROM ItemTable WHERE key = ?",
                    (f"agentHostDaemon:execConfig:{sid}",),
                ).fetchone()
                dconn.close()
                if erow and erow[0]:
                    ecfg = json.loads(erow[0])
                    ewp = ecfg.get("workspacePaths") if isinstance(ecfg, dict) else None
                    if isinstance(ewp, list) and ewp:
                        cwd = str(ewp[0])
            except Exception:
                pass
    if not cwd and root_workspace_uri:
        if root_workspace_uri.startswith("file://"):
            cwd = urllib.parse.unquote(root_workspace_uri[len("file://") :])
        else:
            cwd = root_workspace_uri

    title = (dmeta.get("title") or listing.get("title") or "").strip() or derive_title(
        messages, f"Cursor {sid[:8]}"
    )

    return Session(
        session_id=sid,
        source_harness="cursor",
        title=title,
        created_at=created_at,
        updated_at=updated_at,
        cwd=cwd,
        source_files=[
            SourceFileInfo(
                file_path=str(db_path),
                size=st.st_size,
                mtime_ms=int(st.st_mtime * 1000),
            )
        ],
        messages=messages,
    )


def parse_cursor_transcript(
    path: Path,
    *,
    options: LoadOptions,
    daemon_meta: Optional[dict] = None,
) -> Optional[Session]:
    sid = path.parent.name if path.parent.name != "agent-transcripts" else path.stem
    messages: list[ChatMessage] = []
    notices: list[str] = []

    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue

        role = obj.get("role")
        if role not in ("user", "assistant"):
            if obj.get("type") == "turn_ended" and obj.get("error"):
                notices.append(str(obj["error"]))
                if options.include_developer:
                    messages.append(ChatMessage(role="system", text=f"[turn_ended error] {obj['error']}"))
            continue

        msg_obj = obj.get("message") or {}
        content = msg_obj.get("content")
        texts: list[str] = []
        tools: list[ToolEvent] = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    t = block.get("text")
                    if isinstance(t, str) and t:
                        texts.append(t)
                elif btype == "tool_use" and options.include_tools:
                    name = str(block.get("name") or "tool")
                    inp = block.get("input")
                    body = inp if isinstance(inp, str) else json.dumps(inp or {}, ensure_ascii=False)
                    tools.append(ToolEvent(kind="call", name=name, call_id="", content=body))

        raw_text = "\n".join(texts).strip()
        text = (
            raw_text
            if options.keep_boilerplate
            else strip_harness_boilerplate(raw_text, "cursor")
        )
        if not text and not tools:
            continue

        messages.append(
            ChatMessage(
                role=role,
                text=text,
                raw_text=raw_text,
                tools=tools,
            )
        )

    if not messages:
        return None

    st = path.stat()
    dmeta = daemon_meta or {}
    created_at = normalize_iso_timestamp(dmeta.get("createdAtMs")) or normalize_iso_timestamp(st.st_ctime)
    updated_at = normalize_iso_timestamp(dmeta.get("updatedAtMs")) or normalize_iso_timestamp(st.st_mtime)

    cwd = ""
    wpaths = dmeta.get("workspacePaths")
    if isinstance(wpaths, list) and wpaths:
        cwd = str(wpaths[0])
    elif "projects" in path.parts:
        try:
            idx = path.parts.index("projects")
            cwd = decode_cursor_project_slug(path.parts[idx + 1])
        except Exception:
            pass

    title = (dmeta.get("title") or "").strip() or derive_title(messages, f"Cursor {sid[:8]}")

    return Session(
        session_id=sid,
        source_harness="cursor",
        title=title,
        created_at=created_at,
        updated_at=updated_at,
        cwd=cwd,
        source_files=[
            SourceFileInfo(
                file_path=str(path),
                size=st.st_size,
                mtime_ms=int(st.st_mtime * 1000),
            )
        ],
        messages=messages,
        notices=notices,
    )


def _write_grok_daemon_session(
    daemon_dir: Path,
    target_sid: str,
    session: Session,
    kept: list[ChatMessage],
    cwd: str,
    *,
    register_molten_workspace: bool = False,
) -> Path:
    sess_dir = daemon_dir / "sessions" / target_sid
    sess_dir.mkdir(parents=True, exist_ok=True)
    db_path = sess_dir / "session.sqlite"
    meta_path = sess_dir / "meta.json"

    created_ms = _iso_to_ms(normalize_iso_timestamp(session.created_at) or datetime.now(timezone.utc).isoformat())
    updated_ms = _iso_to_ms(normalize_iso_timestamp(session.updated_at) or datetime.now(timezone.utc).isoformat())

    blobs: dict[str, bytes] = {}

    def put_blob(raw: bytes) -> bytes:
        digest = hashlib.sha256(raw).digest()
        blobs[digest.hex()] = raw
        return digest

    # 1. JSON prompt messages (used for model context & quick inspection)
    prompt_shas: list[bytes] = []
    for m in kept:
        role = m.role if m.role in ("user", "assistant", "system") else "assistant"
        parts: list[str] = []
        if m.tools:
            for t in m.tools:
                parts.append(f"[{t.kind} {t.name}] {t.content[:800]}")
        if m.text:
            parts.append(m.text)
        body_text = "\n\n".join(parts).strip()
        if not body_text:
            continue
        payload = json.dumps({"role": role, "content": body_text}, ensure_ascii=False).encode("utf-8")
        prompt_shas.append(put_blob(payload))

    # 2. Group messages into ConversationTurnStructure entries (used by Grok Build / Cursor UI)
    turns_grouped: list[tuple[str, list[ChatMessage]]] = []
    cur_user: Optional[str] = None
    cur_replies: list[ChatMessage] = []
    for m in kept:
        if m.role == "user":
            if cur_user is not None or cur_replies:
                turns_grouped.append((cur_user or "(continued)", cur_replies))
            cur_user = m.text or "(user message)"
            cur_replies = []
        else:
            if cur_user is None:
                cur_user = "(imported context)"
            cur_replies.append(m)
    if cur_user is not None or cur_replies:
        turns_grouped.append((cur_user or "(session)", cur_replies))

    turn_shas: list[bytes] = []
    for turn_idx, (u_text, replies) in enumerate(turns_grouped):
        req_uuid = str(uuid.uuid5(uuid.UUID(target_sid), f"grok-turn:{turn_idx}"))
        user_pb = _pb_field_str(1, u_text) + _pb_field_str(2, req_uuid)
        user_sha = put_blob(user_pb)

        step_shas: list[bytes] = []
        for rep in replies:
            for rtxt in rep.reasoning:
                if rtxt.strip():
                    think_pb = _pb_field_str(1, rtxt.strip()) + _pb_field_varint(2, 1)
                    step_pb = _pb_field_bytes(3, think_pb)
                    step_shas.append(put_blob(step_pb))

            chunks: list[str] = []
            if rep.tools:
                for t in rep.tools:
                    chunks.append(f"`[{t.kind} {t.name}]` {t.content[:800]}")
            if rep.text:
                chunks.append(rep.text)
            rep_txt = "\n\n".join(chunks).strip()
            if rep_txt:
                asst_pb = _pb_field_str(1, rep_txt)
                step_pb = _pb_field_bytes(1, asst_pb)
                step_shas.append(put_blob(step_pb))

        agent_turn_pb = (
            _pb_field_bytes(1, user_sha)
            + b"".join(_pb_field_bytes(2, ssha) for ssha in step_shas)
            + _pb_field_str(3, req_uuid)
        )
        turn_pb = _pb_field_bytes(1, agent_turn_pb)
        turn_shas.append(put_blob(turn_pb))

    # 3. ConversationStateStructure root blob (manifestVersion 1 = "structure")
    root_pb = (
        b"".join(_pb_field_bytes(1, psha) for psha in prompt_shas)
        + b"".join(_pb_field_bytes(8, tsha) for tsha in turn_shas)
        + (_pb_field_str(9, Path(cwd).as_uri()) if cwd else b"")
        + _pb_field_str(22, "ide")
        + _pb_field_varint(26, created_ms)
    )
    root_hex = put_blob(root_pb).hex()

    if db_path.exists():
        db_path.unlink()
    for ext in ("-wal", "-shm"):
        p_ext = Path(str(db_path) + ext)
        if p_ext.exists():
            p_ext.unlink()

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 10000")
    try:
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
            conn.execute("CREATE TABLE IF NOT EXISTS cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")

            manifest = {
                "manifestVersion": 1,
                "sessionId": target_sid,
                "origin": "host-native",
                "createdAtMs": created_ms,
                "migratedBlobCount": len(blobs),
                "latestRootBlobIdHex": root_hex,
            }
            listing = {
                "title": session.title,
                "isArchived": False,
                "updatedAtMs": updated_ms,
            }
            conn.execute(
                "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                ("agentHost:sessionManifest", json.dumps(manifest, separators=(",", ":"))),
            )
            conn.execute(
                "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                ("agentHost:listingProjection", json.dumps(listing, separators=(",", ":"))),
            )
            for bhex, braw in blobs.items():
                conn.execute(
                    "INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)",
                    (f"agentKv:blob:{bhex}", braw),
                )
    finally:
        conn.close()

    meta_payload = {
        "schemaVersion": 1,
        "sessionId": target_sid,
        "origin": "host-native",
        "createdAtMs": created_ms,
        "updatedAtMs": updated_ms,
        "title": session.title,
        "isArchived": False,
        "workspacePaths": [cwd],
        "latestRootBlobIdHex": root_hex,
    }
    meta_path.write_text(json.dumps(meta_payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")

    # 4. Register execConfig in daemon data.sqlite
    data_db = daemon_dir / "data.sqlite"
    slug = encode_cursor_project_slug(cwd)
    exec_cfg = {
        "workspacePaths": [cwd],
        "projectDir": str(daemon_dir / "projects" / slug),
    }
    dconn = sqlite3.connect(str(data_db), timeout=30.0)
    dconn.execute("PRAGMA busy_timeout = 10000")
    try:
        with dconn:
            dconn.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
            dconn.execute("CREATE TABLE IF NOT EXISTS cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
            dconn.execute(
                "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                (f"agentHostDaemon:execConfig:{target_sid}", json.dumps(exec_cfg, separators=(",", ":"))),
            )
    finally:
        dconn.close()

    # 5. Ensure workspace is listed in Grok Build sidebar-state.json if importing to live daemon
    if (
        register_molten_workspace
        and cwd
        and not is_non_project_cwd(cwd)
        and DEFAULT_MOLTEN_SIDEBAR_STATE.exists()
    ):
        try:
            candidate_root = resolve_project_workspace_root(cwd)
            if not is_non_project_cwd(candidate_root) and os.path.isdir(candidate_root):
                sstate = json.loads(DEFAULT_MOLTEN_SIDEBAR_STATE.read_text(encoding="utf-8"))
                wss = sstate.get("workspaces")
                if isinstance(wss, list):
                    existing_paths = {
                        os.path.normpath(str(w.get("path") or ""))
                        for w in wss
                        if isinstance(w, dict)
                    }
                    if candidate_root not in existing_paths:
                        wss.append({"path": candidate_root, "lastUsedAtMs": updated_ms})
                        atomic_write_text(
                            DEFAULT_MOLTEN_SIDEBAR_STATE,
                            json.dumps(sstate, separators=(",", ":"), ensure_ascii=False),
                        )
        except Exception:
            pass

    return db_path


class CursorAdapter(HarnessAdapter):
    name = "cursor"
    aliases = ("cursor-agent", "grok-build", "grok")
    display_name = "Grok Build / Cursor (~/.grok & ~/.cursor)"
    can_read = True
    can_write = True

    def _discover_transcript_files(self, source: Path) -> list[Path]:
        if source.is_file():
            return [source]
        if not source.exists():
            return []
        return sorted(source.glob("*/agent-transcripts/*/*.jsonl"))

    def _discover_daemon_dirs(self, source: Path) -> list[Path]:
        if source.is_file():
            return [source.parent] if source.name == "session.sqlite" else []
        if not source.exists():
            return []
        if (source / "session.sqlite").exists():
            return [source]
        if (source / "sessions").exists():
            source = source / "sessions"
        return sorted(p.parent for p in source.glob("*/session.sqlite"))

    def detect(self) -> HarnessStatus:
        binary = find_binary("cursor") or find_binary("grok-build")
        app_exists = Path("/Applications/Cursor.app").exists()
        tfiles = self._discover_transcript_files(DEFAULT_CURSOR_PROJECTS_DIR)
        ddirs = self._discover_daemon_dirs(DEFAULT_GROK_DAEMON_SESSIONS)
        sids = {d.name for d in ddirs} | {f.parent.name for f in tfiles}
        installed = (
            DEFAULT_CURSOR_DIR.exists()
            or DEFAULT_GROK_DAEMON_DIR.exists()
            or binary is not None
            or app_exists
        )
        locs = [
            str(p)
            for p in (DEFAULT_GROK_DAEMON_SESSIONS, DEFAULT_CURSOR_DIR, DEFAULT_CURSOR_PROJECTS_DIR)
            if p.exists()
        ]
        return HarnessStatus(
            name=self.name,
            display_name=self.display_name,
            installed=installed,
            can_read=True,
            can_write=True,
            session_count=len(sids),
            locations=locs,
            binary=binary,
        )

    def load_sessions(self, options: LoadOptions) -> list[Session]:
        by_sid: dict[str, Session] = {}
        dmeta = _load_grok_daemon_meta()

        if options.source:
            src = options.source
            for d in self._discover_daemon_dirs(src):
                sess = parse_grok_daemon_session(d, options=options)
                if sess:
                    by_sid[sess.session_id] = sess
            for f in self._discover_transcript_files(src):
                sid = f.parent.name
                if sid in by_sid:
                    continue
                sess = parse_cursor_transcript(f, options=options, daemon_meta=dmeta.get(sid))
                if sess:
                    by_sid[sess.session_id] = sess
        else:
            for d in self._discover_daemon_dirs(DEFAULT_GROK_DAEMON_SESSIONS):
                sess = parse_grok_daemon_session(d, options=options)
                if sess:
                    by_sid[sess.session_id] = sess
            for f in self._discover_transcript_files(DEFAULT_CURSOR_PROJECTS_DIR):
                sid = f.parent.name
                if sid in by_sid:
                    continue
                sess = parse_cursor_transcript(f, options=options, daemon_meta=dmeta.get(sid))
                if sess:
                    by_sid[sess.session_id] = sess

        return filter_sessions(list(by_sid.values()), options)

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        is_custom_target = options.target is not None
        target = options.target
        is_custom_daemon = bool(
            target
            and (
                (target / "sessions").exists()
                or "grok" in target.name.lower()
                or "daemon" in target.name.lower()
            )
        )
        projects_dir = target if (is_custom_target and not is_custom_daemon) else DEFAULT_CURSOR_PROJECTS_DIR
        daemon_dir = target if is_custom_daemon else (None if is_custom_target else DEFAULT_GROK_DAEMON_DIR)

        prepared = prepare_sessions_for_target(sessions, self.name, options)
        results: list[ImportResult] = []
        for prep in prepared:
            target_sid = prep.target_id
            kept = prep.messages
            cwd = prep.cwd
            slug = encode_cursor_project_slug(cwd)
            transcript_file = projects_dir / slug / "agent-transcripts" / target_sid / f"{target_sid}.jsonl"
            daemon_db = (daemon_dir / "sessions" / target_sid / "session.sqlite") if daemon_dir else None

            exists = transcript_file.exists() or (daemon_db is not None and daemon_db.exists())
            if exists and not options.overwrite:
                detail = str(daemon_db) if (daemon_db and daemon_db.exists()) else str(transcript_file)
                results.append(
                    ImportResult(
                        target_harness=self.name,
                        source_harness=prep.source_harness,
                        session_id=prep.session_id,
                        target_id=target_sid,
                        title=prep.title,
                        status="skipped_existing",
                        message_count=len(kept),
                        detail=detail,
                    )
                )
                continue

            detail = str(daemon_db or transcript_file)
            if options.dry_run:
                results.append(
                    ImportResult(
                        target_harness=self.name,
                        source_harness=prep.source_harness,
                        session_id=prep.session_id,
                        target_id=target_sid,
                        title=prep.title,
                        status="dry_run",
                        message_count=len(kept),
                        detail=detail,
                    )
                )
                continue

            normalized_session = Session(
                session_id=prep.session_id,
                source_harness=prep.source_harness,
                title=prep.title,
                created_at=prep.created_at,
                updated_at=prep.updated_at,
                cwd=cwd,
                model=prep.target_model or None,
                messages=kept,
            )

            # Write Grok Build / Cursor agent-host-daemon session when applicable
            if daemon_dir is not None:
                written_db = _write_grok_daemon_session(
                    daemon_dir,
                    target_sid,
                    normalized_session,
                    kept,
                    cwd,
                    register_molten_workspace=(not is_custom_target),
                )
                detail = str(written_db)

            # Write readable agent-transcripts JSONL as well (unless target is explicitly daemon-only)
            if not is_custom_daemon:
                transcript_file.parent.mkdir(parents=True, exist_ok=True)
                lines: list[str] = []
                for msg in kept:
                    if msg.role == "user":
                        text = f"<user_query>\n{msg.text}\n</user_query>"
                        lines.append(
                            json.dumps(
                                {"role": "user", "message": {"content": [{"type": "text", "text": text}]}},
                                ensure_ascii=False,
                            )
                        )
                    else:
                        blocks: list[dict] = [{"type": "text", "text": msg.text}]
                        for t in msg.tools:
                            if t.kind == "call":
                                try:
                                    inp = json.loads(t.content) if t.content.startswith("{") else {"input": t.content}
                                except Exception:
                                    inp = {"input": t.content}
                                blocks.append({"type": "tool_use", "name": t.name, "input": inp})
                        lines.append(
                            json.dumps(
                                {"role": "assistant", "message": {"content": blocks}},
                                ensure_ascii=False,
                            )
                        )
                lines.append(json.dumps({"type": "turn_ended", "status": "success"}))
                atomic_write_text(transcript_file, "\n".join(lines) + "\n")

            results.append(
                ImportResult(
                    target_harness=self.name,
                    source_harness=prep.source_harness,
                    session_id=prep.session_id,
                    target_id=target_sid,
                    title=prep.title,
                    status="overwritten" if exists else "imported",
                    message_count=len(kept),
                    detail=detail,
                )
            )

        return results

    def delete_sessions(self, sessions: list[Session], options: DeleteOptions) -> list[DeleteResult]:
        daemon_dirs_by_sid: dict[str, list[Path]] = {}
        transcript_targets_by_sid: dict[str, list[Path]] = {}

        if options.target is not None:
            for d in self._discover_daemon_dirs(options.target):
                daemon_dirs_by_sid.setdefault(d.name, []).append(d)
            for f in self._discover_transcript_files(options.target):
                sid = f.parent.name
                transcript_targets_by_sid.setdefault(sid, []).append(f.parent if f.parent.name == sid else f)
        else:
            for d in self._discover_daemon_dirs(DEFAULT_GROK_DAEMON_SESSIONS):
                daemon_dirs_by_sid.setdefault(d.name, []).append(d)
            for f in self._discover_transcript_files(DEFAULT_CURSOR_PROJECTS_DIR):
                sid = f.parent.name
                transcript_targets_by_sid.setdefault(sid, []).append(f.parent if f.parent.name == sid else f)

        results: list[DeleteResult] = []
        results_by_sid: dict[str, list[DeleteResult]] = {}
        daemon_dbs_to_clean: dict[Path, set[str]] = {}

        for s in sessions:
            sid = s.session_id
            targets: list[Path] = []
            seen: set[Path] = set()

            def _add(p: Path) -> None:
                if not p.exists():
                    return
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    targets.append(p)

            for d in daemon_dirs_by_sid.get(sid, []):
                _add(d)
            for t in transcript_targets_by_sid.get(sid, []):
                _add(t)
            for sf in s.source_files:
                p = Path(sf.file_path)
                if not p.exists():
                    continue
                if p.name == "session.sqlite" and p.parent.name == sid:
                    _add(p.parent)
                elif p.parent.name == sid and p.parent.parent.name == "agent-transcripts":
                    _add(p.parent)
                else:
                    _add(p)

            if not targets:
                res = DeleteResult(
                    harness=self.name,
                    session_id=sid,
                    title=s.title,
                    status="not_found",
                    detail=str(options.target or DEFAULT_CURSOR_PROJECTS_DIR),
                )
                results.append(res)
                continue

            if options.dry_run:
                results.append(
                    DeleteResult(
                        harness=self.name,
                        session_id=sid,
                        title=s.title,
                        status="dry_run",
                        detail=", ".join(str(p) for p in targets),
                        removed_paths=[str(p) for p in targets],
                    )
                )
                continue

            removed_paths: list[str] = []
            modes: set[str] = set()
            errs: list[str] = []
            for p in targets:
                if p.is_dir() and (p / "session.sqlite").exists():
                    daemon_root = p.parent.parent if p.parent.name == "sessions" else p.parent
                    daemon_db = daemon_root / "data.sqlite"
                    if daemon_db.exists():
                        daemon_dbs_to_clean.setdefault(daemon_db, set()).add(sid)
                try:
                    ok, mode = remove_path(p, permanent=options.permanent, trash_dir=options.trash_dir)
                    if ok:
                        removed_paths.append(str(p))
                        modes.add(mode)
                except Exception as exc:
                    errs.append(f"{p}: {exc}")

            if errs:
                res = DeleteResult(
                    harness=self.name,
                    session_id=sid,
                    title=s.title,
                    status="error",
                    detail=", ".join(removed_paths),
                    removed_paths=removed_paths,
                    error="; ".join(errs),
                )
            else:
                status = "trashed" if modes == {"trashed"} else ("deleted" if removed_paths else "not_found")
                res = DeleteResult(
                    harness=self.name,
                    session_id=sid,
                    title=s.title,
                    status=status,
                    detail=", ".join(removed_paths),
                    removed_paths=removed_paths,
                )
            results.append(res)
            results_by_sid.setdefault(sid, []).append(res)

        for daemon_db, sids in daemon_dbs_to_clean.items():
            if not daemon_db.exists():
                continue
            try:
                if options.backup:
                    from .t3 import backup_sqlite_db
                    backup_sqlite_db(daemon_db)
                conn = sqlite3.connect(str(daemon_db), timeout=15.0)
                conn.execute("PRAGMA busy_timeout = 10000")
                try:
                    with conn:
                        for sid in sids:
                            conn.execute(
                                "DELETE FROM ItemTable WHERE key = ?",
                                (f"agentHostDaemon:execConfig:{sid}",),
                            )
                finally:
                    conn.close()
            except Exception as exc:
                err_msg = f"Failed to clean {daemon_db.name}: {exc}"
                for sid in sids:
                    for res in results_by_sid.get(sid, []):
                        res.status = "error"
                        res.error = f"{res.error}; {err_msg}" if res.error else err_msg

        return results
