from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Optional

from ..exporters import export_sessions, render_markdown
from ..import_pipeline import (
    PreparedSession,
    atomic_write_bytes,
    atomic_write_text,
    backup_file,
    is_app_process_running,
    is_non_project_cwd,
    is_path_within_workspace,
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
    deterministic_uuid,
    filter_sessions,
    find_binary,
)


DEFAULT_AGY_DIR = Path.home() / ".gemini" / "antigravity"
DEFAULT_AGY_BUNDLE_DIR = DEFAULT_AGY_DIR / "imported_chats"
DEFAULT_T3_AGY_GLOB_ROOT = Path.home() / ".t3" / "userdata" / "providers" / "antigravity"


def discover_antigravity_roots(explicit_source: Optional[Path] = None) -> list[Path]:
    if explicit_source is not None:
        return [explicit_source] if explicit_source.exists() else []
    roots: list[Path] = []
    if DEFAULT_AGY_DIR.exists():
        roots.append(DEFAULT_AGY_DIR)
    if DEFAULT_T3_AGY_GLOB_ROOT.exists():
        for child in sorted(DEFAULT_T3_AGY_GLOB_ROOT.iterdir()):
            acp_dir = child / "antigravity-acp"
            if acp_dir.exists():
                roots.append(acp_dir)
    return roots


def _parse_file_uri(uri: str) -> str:
    s = str(uri or "").strip()
    if s.startswith("file://"):
        return urllib.parse.unquote(s[len("file://") :])
    return s


def _parse_workspace_uris(raw: str) -> str:
    if not raw:
        return ""
    try:
        uris = json.loads(raw)
        if isinstance(uris, list) and uris:
            return _parse_file_uri(str(uris[0]))
    except Exception:
        pass
    return ""


def _ag_projects_dir(ag_root: Path) -> Path:
    return ag_root.parent / "config" / "projects"


def _load_ag_config_projects(projects_dir: Path) -> dict[str, tuple[str, str]]:
    """Return {project_id: (name, folder_path)} from Antigravity's config/projects/*.json."""
    out: dict[str, tuple[str, str]] = {}
    if not projects_dir.exists():
        return out
    for jf in sorted(projects_dir.glob("*.json")):
        try:
            data = json.loads(jf.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        pid = str(data.get("id") or jf.stem).strip()
        name = str(data.get("name") or "").strip()
        folder = ""
        resources = (data.get("projectResources") or {}).get("resources")
        if isinstance(resources, list):
            for res in resources:
                if isinstance(res, dict) and res.get("folderUri"):
                    folder = _parse_file_uri(str(res["folderUri"]))
                    if folder:
                        break
        if pid:
            out[pid] = (name, folder)
    return out


def _load_summaries_map(root: Path) -> dict[str, dict]:
    db_path = root / "conversation_summaries.db"
    if not db_path.exists():
        return {}
    cfg_projects = _load_ag_config_projects(_ag_projects_dir(root))
    out: dict[str, dict] = {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        for cid, title, preview, lmt, workspace_uris, project_id, parent_id in conn.execute(
            """
            SELECT conversation_id, title, preview, last_modified_time, workspace_uris, project_id, parent_conversation_id
            FROM conversation_summaries
            """
        ):
            pid = str(project_id or "")
            cwd = _parse_workspace_uris(workspace_uris)
            if not cwd and pid in cfg_projects:
                cwd = cfg_projects[pid][1]
            out[cid] = {
                "title": title or preview or "",
                "last_modified_time": normalize_iso_timestamp(lmt),
                "cwd": cwd,
                "project_id": pid,
                "parent_conversation_id": parent_id or "",
            }
        conn.close()
    except Exception:
        pass
    return out


def _parse_antigravity_transcript(
    transcript_path: Path,
    *,
    conversation_id: str,
    summary_meta: Optional[dict],
    options: LoadOptions,
    app_data_dir: Path,
) -> Optional[Session]:
    messages: list[ChatMessage] = []
    created_at = ""
    updated_at = ""
    model: Optional[str] = None
    pending_tools: list[ToolEvent] = []
    pending_reasoning: list[str] = []

    for line in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue

        ts = normalize_iso_timestamp(obj.get("created_at") or "")
        if ts:
            if not created_at or ts < created_at:
                created_at = ts
            if not updated_at or ts > updated_at:
                updated_at = ts

        stype = obj.get("type")
        source = obj.get("source")

        if stype == "USER_INPUT" or source == "USER_EXPLICIT":
            raw_text = str(obj.get("content") or "")
            text = raw_text if options.keep_boilerplate else strip_harness_boilerplate(raw_text, "antigravity")
            if text:
                messages.append(
                    ChatMessage(
                        role="user",
                        text=text,
                        raw_text=raw_text,
                        timestamp=ts,
                    )
                )

        elif stype == "PLANNER_RESPONSE":
            if obj.get("model"):
                model = str(obj["model"])
            thinking = obj.get("thinking")
            if options.include_reasoning and isinstance(thinking, str) and thinking.strip():
                pending_reasoning.append(thinking.strip())

            if options.include_tools and isinstance(obj.get("tool_calls"), list):
                for tc in obj["tool_calls"]:
                    if isinstance(tc, dict):
                        tname = str(tc.get("name") or "tool")
                        args = tc.get("args")
                        body = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)
                        pending_tools.append(
                            ToolEvent(kind="call", name=tname, call_id="", content=body, timestamp=ts)
                        )

            raw_text = str(obj.get("content") or obj.get("response") or obj.get("text") or "").strip()
            text = raw_text if options.keep_boilerplate else strip_harness_boilerplate(raw_text, "antigravity")
            if text or (options.include_tools and pending_tools and not obj.get("tool_calls")):
                messages.append(
                    ChatMessage(
                        role="assistant",
                        text=text or "(assistant tool step)",
                        raw_text=text,
                        timestamp=ts,
                        model=model,
                        tools=pending_tools if options.include_tools else [],
                        reasoning=pending_reasoning if options.include_reasoning else [],
                    )
                )
                pending_tools = []
                pending_reasoning = []

        elif stype == "GENERIC" and options.include_tools:
            content = str(obj.get("content") or obj.get("error") or "").strip()
            if content:
                pending_tools.append(
                    ToolEvent(kind="output", name="tool_output", call_id="", content=content, timestamp=ts)
                )

        elif stype in ("SYSTEM_MESSAGE", "ERROR_MESSAGE") and options.include_developer:
            content = str(obj.get("content") or obj.get("error") or "").strip()
            if content:
                messages.append(ChatMessage(role="system", text=content, raw_text=content, timestamp=ts))

    if options.include_tools and (pending_tools or pending_reasoning):
        messages.append(
            ChatMessage(
                role="assistant",
                text="(tool activity without final assistant text)",
                timestamp=updated_at or created_at,
                model=model,
                tools=pending_tools,
                reasoning=pending_reasoning,
            )
        )

    if not messages:
        return None

    meta = summary_meta or {}
    if meta.get("parent_conversation_id") and not options.include_subagents:
        return None

    st = transcript_path.stat()
    created_at = created_at or normalize_iso_timestamp(st.st_ctime)
    updated_at = meta.get("last_modified_time") or updated_at or created_at
    cwd = meta.get("cwd") or ""
    title = (meta.get("title") or "").strip() or derive_title(messages, f"Antigravity {conversation_id[:8]}")

    return Session(
        session_id=conversation_id,
        source_harness="antigravity",
        title=title,
        created_at=created_at,
        updated_at=updated_at,
        cwd=cwd,
        model=model,
        model_provider="google",
        source_files=[
            SourceFileInfo(
                file_path=str(transcript_path),
                size=st.st_size,
                mtime_ms=int(st.st_mtime * 1000),
            )
        ],
        messages=messages,
        metadata={"app_data_dir": str(app_data_dir)},
    )


def _build_seed_prompt(session: Session, max_chars: int = 24000) -> str:
    md = render_markdown(session)
    if len(md) > max_chars:
        md = md[:max_chars] + "\n\n... [transcript truncated; full export saved locally]\n"
    return (
        f"You are receiving an imported {session.source_harness} chat transcript for context continuity.\n"
        "Acknowledge briefly that the imported transcript is loaded and summarize the current state "
        "in 2-3 bullet points so we can continue working from here.\n\n"
        f"{md}"
    )


def _create_via_conversation_service(
    session: Session,
    *,
    ls_address: str,
    csrf_token: str,
    model: str = "flash",
    project_id: Optional[str] = None,
    empty: bool = False,
    max_context_chars: int = 24000,
) -> str:
    url = f"http://{ls_address}/product.v1.ConversationService/CreateConversation"
    body: dict = {
        "title": session.title,
        "model": model,
        "tags": ["imported", session.source_harness],
    }
    if project_id:
        body["projectId"] = project_id
    if not empty:
        body["prompt"] = [{"text": _build_seed_prompt(session, max_chars=max_context_chars)}]

    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    conv = data.get("conversation") or {}
    cid = conv.get("id")
    if not cid:
        raise RuntimeError(f"ConversationService returned unexpected response: {data}")
    return str(cid)


def _pb_varint(val: int) -> bytes:
    if val < 0:
        val = 0
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_field_varint(field_num: int, val: int) -> bytes:
    return _pb_varint((field_num << 3) | 0) + _pb_varint(val)


def _pb_field_bytes(field_num: int, data: bytes) -> bytes:
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(data)) + data


def _pb_field_str(field_num: int, text: str) -> bytes:
    return _pb_field_bytes(field_num, text.encode("utf-8"))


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


def _pb_read_fields(data: bytes) -> list[tuple[int, int, bytes]]:
    """Parse top-level protobuf fields preserving raw serialized chunks per field."""
    idx = 0
    fields: list[tuple[int, int, bytes]] = []
    n = len(data)
    while idx < n:
        start = idx
        tag, idx = _pb_read_varint(data, idx)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            _, idx = _pb_read_varint(data, idx)
        elif wire_type == 1:
            idx += 8
        elif wire_type == 2:
            ln, idx = _pb_read_varint(data, idx)
            idx += ln
        elif wire_type == 5:
            idx += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type}")
        if idx > n:
            raise ValueError("Truncated protobuf field")
        fields.append((field_num, wire_type, data[start:idx]))
    return fields


def _pb_extract_first_string_payload(field_chunk: bytes) -> str:
    """Given a top-level wire-type-2 field chunk, extract inner field 1 string."""
    idx = 0
    _, idx = _pb_read_varint(field_chunk, idx)
    ln, idx = _pb_read_varint(field_chunk, idx)
    inner = field_chunk[idx : idx + ln]
    pos = 0
    while pos < len(inner):
        tag, pos = _pb_read_varint(inner, pos)
        fn = tag >> 3
        wt = tag & 0x07
        if wt == 0:
            _, pos = _pb_read_varint(inner, pos)
        elif wt == 1:
            pos += 8
        elif wt == 2:
            fln, pos = _pb_read_varint(inner, pos)
            payload = inner[pos : pos + fln]
            pos += fln
            if fn == 1:
                return payload.decode("utf-8", errors="replace")
        elif wt == 5:
            pos += 4
        else:
            break
    return ""


def _upsert_agyhub_summaries_pb(
    ag_root: Path,
    upserts: dict[str, bytes],
    *,
    do_backup: bool = True,
) -> Path:
    """Update agyhub_summaries_proto.pb atomically (field 1 map + purge field 2 tombstones)."""
    pb_path = ag_root / "agyhub_summaries_proto.pb"
    out_chunks: list[bytes] = []

    if pb_path.exists():
        if do_backup:
            backup_file(pb_path)
        raw = pb_path.read_bytes()
        if raw:
            try:
                for fn, wt, chunk in _pb_read_fields(raw):
                    if fn in (1, 2) and wt == 2:
                        entry_cid = _pb_extract_first_string_payload(chunk)
                        if entry_cid in upserts:
                            continue
                    out_chunks.append(chunk)
            except Exception:
                out_chunks = []

    for cid, raw_summary in upserts.items():
        map_entry = _pb_field_str(1, cid) + _pb_field_bytes(2, raw_summary)
        out_chunks.append(_pb_field_bytes(1, map_entry))

    atomic_write_bytes(pb_path, b"".join(out_chunks))
    return pb_path


def _tombstone_agyhub_summaries_pb(
    ag_root: Path,
    cids: set[str],
    *,
    do_backup: bool = True,
) -> Optional[Path]:
    """Remove field 1 entries for cids and record field 2 tombstones in agyhub_summaries_proto.pb."""
    pb_path = ag_root / "agyhub_summaries_proto.pb"
    if not pb_path.exists() or not cids:
        return None
    if do_backup:
        backup_file(pb_path)

    out_chunks: list[bytes] = []
    raw = pb_path.read_bytes()
    if raw:
        try:
            for fn, wt, chunk in _pb_read_fields(raw):
                if fn in (1, 2) and wt == 2:
                    entry_cid = _pb_extract_first_string_payload(chunk)
                    if entry_cid in cids:
                        continue
                out_chunks.append(chunk)
        except Exception:
            out_chunks = []

    now = time.time()
    sec = max(0, int(now))
    nanos = max(0, int((now - sec) * 1_000_000_000))
    for cid in sorted(cids):
        tombstone = _pb_field_str(1, cid) + _pb_field_bytes(2, _pb_timestamp(sec, nanos))
        out_chunks.append(_pb_field_bytes(2, tombstone))

    atomic_write_bytes(pb_path, b"".join(out_chunks))
    return pb_path


def _parse_ts_parts(iso_str: str, fallback_sec: Optional[float] = None) -> tuple[int, int, str, str]:
    dt: Optional[datetime] = None
    raw = (iso_str or "").strip()
    if raw:
        try:
            iso_fixed = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            dt = datetime.fromisoformat(iso_fixed)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
        except Exception:
            dt = None
    if dt is None:
        epoch = fallback_sec if fallback_sec is not None else time.time()
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    sec = max(0, int(dt.timestamp()))
    nanos = max(0, int(dt.microsecond) * 1000)
    sqlite_str = dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond:06d}+00:00"
    iso_z = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return sec, nanos, sqlite_str, iso_z


def _pb_timestamp(sec: int, nanos: int) -> bytes:
    data = _pb_field_varint(1, sec)
    if nanos:
        data += _pb_field_varint(2, nanos)
    return data


def _cwd_to_file_uri(cwd: str) -> str:
    clean = (cwd or "").strip()
    if not clean:
        return ""
    if clean.startswith("file://"):
        return clean
    if os.path.isabs(clean):
        return "file://" + urllib.parse.quote(clean, safe="/:@-._~")
    return "file://" + urllib.parse.quote("/" + clean.lstrip("/"), safe="/:@-._~")


def _pbtxt_escape(text: str) -> str:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    return (
        clean.replace("\\", "\\\\")
        .replace('"', '\\"')
    )


def _format_step_text(msg: ChatMessage, *, include_tools: bool) -> str:
    parts: list[str] = []
    body = (msg.text or "").strip()
    if body:
        parts.append(body)
    if include_tools and msg.tools:
        tool_lines = []
        for t in msg.tools:
            prefix = "Tool Call" if t.kind == "call" else "Tool Output"
            snippet = (t.content or "").strip()
            if len(snippet) > 1500:
                snippet = snippet[:1500] + "\n... [truncated]"
            tool_lines.append(f"[{prefix}: {t.name}]\n{snippet}" if snippet else f"[{prefix}: {t.name}]")
        if tool_lines:
            parts.append("\n\n".join(tool_lines))
    return "\n\n".join(parts).strip() or "(empty message)"


def _ensure_conversation_summaries_schema(conn: sqlite3.Connection) -> set[str]:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT "",
            preview TEXT NOT NULL DEFAULT "",
            step_count INTEGER NOT NULL DEFAULT 0,
            last_modified_time DATETIME NOT NULL,
            workspace_uris TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT "",
            source TEXT NOT NULL DEFAULT "",
            project_id TEXT NOT NULL DEFAULT "",
            agent_name TEXT NOT NULL DEFAULT "",
            parent_conversation_id TEXT NOT NULL DEFAULT "",
            nesting_depth INTEGER NOT NULL DEFAULT 0,
            battle_id TEXT NOT NULL DEFAULT "",
            winning_conversation_id TEXT NOT NULL DEFAULT "",
            not_fully_idle NUMERIC NOT NULL DEFAULT false,
            killed NUMERIC NOT NULL DEFAULT false,
            last_user_input_time DATETIME NOT NULL,
            last_user_input_step_index INTEGER NOT NULL DEFAULT -1,
            app_data_dir TEXT NOT NULL DEFAULT "",
            raw_summary BLOB,
            group_id TEXT NOT NULL DEFAULT ""
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conversation_summaries_last_user_input_time "
        "ON conversation_summaries(last_user_input_time)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conversation_summaries_last_modified_time "
        "ON conversation_summaries(last_modified_time)"
    )
    return {str(row[1]) for row in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()}


def _resolve_ag_project_id(
    conn: Optional[sqlite3.Connection],
    *,
    ag_root: Path,
    cwd: str,
    file_uri: str,
    explicit_project_id: Optional[str],
    create_if_missing: bool = False,
) -> tuple[str, str]:
    """Return (project_id, project_label) matching or registering the origin workspace in Antigravity."""
    projects_dir = _ag_projects_dir(ag_root)
    cfg_projects = _load_ag_config_projects(projects_dir)
    if explicit_project_id:
        pname, _ = cfg_projects.get(explicit_project_id, ("", ""))
        return explicit_project_id, pname or (Path(cwd).name if cwd else "")

    candidate_root = resolve_project_workspace_root(cwd) if (cwd and not is_non_project_cwd(cwd)) else cwd

    # 1. Match existing registered Antigravity config/projects/*.json by workspace path
    if cwd and not is_non_project_cwd(cwd):
        cfg_matches: list[tuple[int, str, str]] = []
        for pid, (pname, folder) in cfg_projects.items():
            if not folder or is_non_project_cwd(folder):
                continue
            if is_path_within_workspace(cwd, folder) or (
                candidate_root and is_path_within_workspace(candidate_root, folder)
            ):
                cfg_matches.append((len(os.path.normpath(folder)), pid, pname or Path(folder).name))
        if cfg_matches:
            cfg_matches.sort(reverse=True)
            _, pid, pname = cfg_matches[0]
            return pid, pname

    # 2. Match existing project_id in conversation_summaries.db
    if conn is not None and file_uri and cwd and not is_non_project_cwd(cwd):
        try:
            ws_json = json.dumps([file_uri])
            row = conn.execute(
                """
                SELECT project_id FROM conversation_summaries
                WHERE workspace_uris = ?
                  AND project_id NOT IN ('', 'default-cli-project', 'outside-of-project')
                ORDER BY last_modified_time DESC
                LIMIT 1
                """,
                (ws_json,),
            ).fetchone()
            if row and row[0]:
                pid = str(row[0])
                pname = cfg_projects.get(pid, ("", ""))[0] or Path(candidate_root).name
                return pid, pname
        except Exception:
            pass

    # 3. Create a project config for concrete workspaces on disk so Antigravity groups the chat cleanly
    if cwd and not is_non_project_cwd(cwd) and os.path.isdir(candidate_root):
        pid = deterministic_uuid("antigravity-project", candidate_root)
        pname = Path(candidate_root).name or candidate_root
        proj_file = projects_dir / f"{pid}.json"
        if create_if_missing and not proj_file.exists():
            proj_uri = _cwd_to_file_uri(candidate_root)
            proj_payload = {
                "id": pid,
                "name": pname,
                "projectResources": {
                    "resources": [{"folderUri": proj_uri}],
                },
                "permissionGrants": {"v2Migrated": True},
                "settings": {},
                "isWorkspaceOnly": False,
            }
            atomic_write_text(proj_file, json.dumps(proj_payload, indent=2, ensure_ascii=False) + "\n")
        return pid, pname

    return "outside-of-project", (Path(cwd).name if cwd else "")


def _derived_uuid(namespace: str, seed: str) -> str:
    ns = uuid.uuid5(uuid.NAMESPACE_URL, f"sessions-bridge:{namespace}")
    return str(uuid.uuid5(ns, str(seed)))


def _conv_db_is_initialized(conv_db_path: Path) -> bool:
    if not conv_db_path.exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{conv_db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            ver = conn.execute("PRAGMA user_version").fetchone()
            return bool(ver and int(ver[0]) >= 1)
        finally:
            conn.close()
    except Exception:
        return False


def _write_conv_sqlite(
    conv_db_path: Path,
    *,
    cid: str,
    tid: str,
    traj_meta_blob: bytes,
    step_rows: list[tuple[int, int, int, bytes, bytes]],
) -> None:
    conv_db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = conv_db_path.with_suffix(".db.tmp")
    for suffix in (".db.tmp", ".db.tmp-wal", ".db.tmp-shm"):
        p = conv_db_path.with_suffix(suffix)
        if p.exists():
            p.unlink()
    conn = sqlite3.connect(str(tmp_path), timeout=30.0)
    try:
        conn.executescript(
            """
            PRAGMA journal_mode = DELETE;
            PRAGMA user_version = 1;
            CREATE TABLE `trajectory_meta` (
                `trajectory_id` text,
                `cascade_id` text,
                `trajectory_type` integer,
                `source` integer,
                PRIMARY KEY (`trajectory_id`)
            );
            CREATE TABLE `steps` (
                `idx` integer,
                `step_type` integer NOT NULL DEFAULT 0,
                `status` integer NOT NULL DEFAULT 0,
                `has_subtrajectory` numeric NOT NULL DEFAULT false,
                `metadata` blob,
                `error_details` blob,
                `permissions` blob,
                `task_details` blob,
                `render_info` blob,
                `step_payload` blob,
                `step_format` integer NOT NULL DEFAULT 0,
                PRIMARY KEY (`idx`)
            );
            CREATE INDEX `idx_steps_status` ON `steps`(`status`);
            CREATE INDEX `idx_steps_step_type` ON `steps`(`step_type`);
            CREATE TABLE `gen_metadata` (
                `idx` integer,
                `data` blob,
                `size` integer NOT NULL DEFAULT 0,
                PRIMARY KEY (`idx`)
            );
            CREATE TABLE `executor_metadata` (
                `idx` integer,
                `data` blob,
                PRIMARY KEY (`idx`)
            );
            CREATE TABLE `parent_references` (
                `idx` integer,
                `data` blob,
                PRIMARY KEY (`idx`)
            );
            CREATE TABLE `trajectory_metadata_blob` (
                `id` text DEFAULT "main",
                `data` blob,
                PRIMARY KEY (`id`)
            );
            CREATE TABLE `battle_mode_infos` (
                `idx` integer,
                `data` blob,
                PRIMARY KEY (`idx`)
            );
            """
        )
        conn.execute(
            "INSERT INTO trajectory_meta (trajectory_id, cascade_id, trajectory_type, source) VALUES (?, ?, 4, 1)",
            (tid, cid),
        )
        conn.execute(
            'INSERT INTO trajectory_metadata_blob (id, data) VALUES ("main", ?)',
            (traj_meta_blob,),
        )
        conn.executemany(
            "INSERT INTO steps (idx, step_type, status, has_subtrajectory, metadata, step_payload, step_format) "
            "VALUES (?, ?, ?, 0, ?, ?, 0)",
            step_rows,
        )
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{conv_db_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    os.replace(tmp_path, conv_db_path)


def _import_session_to_local_store(
    prep: PreparedSession,
    *,
    ag_root: Path,
    options: ImportOptions,
    summaries_conn: Optional[sqlite3.Connection],
    summary_cols: set[str],
    has_fts: bool,
    pb_entries: Optional[set[str]] = None,
) -> tuple[str, str, str, int, Optional[bytes]]:
    cid = prep.target_id
    conv_db_path = ag_root / "conversations" / f"{cid}.db"
    existed_on_disk = conv_db_path.exists()
    db_ok = _conv_db_is_initialized(conv_db_path) if existed_on_disk else False
    # Treat conversations missing from agyhub_summaries_proto.pb or uninitialized DBs (user_version == 0)
    # as automatically repairable; otherwise respect normal skip_existing semantics.
    in_pb = (cid in pb_entries) if pb_entries is not None else True
    existed = existed_on_disk and db_ok and in_pb
    if existed and not options.overwrite:
        return "skipped_existing", cid, str(conv_db_path), 0, None

    kept = prep.messages
    if options.dry_run:
        return "dry_run", cid, str(conv_db_path), len(kept), None

    tid = _derived_uuid("antigravity-traj", cid)
    inv_uuid = _derived_uuid("antigravity-inv", cid)
    file_uri = _cwd_to_file_uri(prep.cwd)
    project_id, proj_label = _resolve_ag_project_id(
        summaries_conn,
        ag_root=ag_root,
        cwd=prep.cwd,
        file_uri=file_uri,
        explicit_project_id=options.project_id,
        create_if_missing=True,
    )

    base_epoch = time.time()
    c_sec, c_nanos, _, _ = _parse_ts_parts(prep.created_at or (kept[0].timestamp if kept else ""), base_epoch)
    u_sec, u_nanos, u_sql, _ = _parse_ts_parts(
        prep.updated_at or (kept[-1].timestamp if kept else ""), float(c_sec + len(kept))
    )

    ws_info_pb = b""
    if file_uri:
        ws_info_pb = _pb_field_str(1, file_uri) + _pb_field_bytes(3, b"")

    traj_meta_blob = b""
    if ws_info_pb:
        traj_meta_blob += _pb_field_bytes(1, ws_info_pb)
    traj_meta_blob += _pb_field_bytes(2, _pb_timestamp(c_sec, c_nanos))
    traj_meta_blob += _pb_field_str(3, inv_uuid)
    traj_meta_blob += _pb_field_str(6, cid)
    if file_uri:
        traj_meta_blob += _pb_field_str(7, file_uri)
    traj_meta_blob += _pb_field_str(18, project_id)
    traj_meta_blob += _pb_field_varint(25, 1)

    step_rows: list[tuple[int, int, int, bytes, bytes]] = []
    transcript_rows: list[dict] = []
    user_bodies: list[str] = []
    agent_bodies: list[str] = []
    last_user_sec, last_user_nanos, last_user_sql = c_sec, c_nanos, u_sql
    last_user_step_idx = -1
    first_user_preview = ""

    for idx, msg in enumerate(kept):
        s_sec, s_nanos, s_sql, s_iso = _parse_ts_parts(msg.timestamp, float(c_sec + idx))
        ts_pb = _pb_timestamp(s_sec, s_nanos)
        step_uuid = deterministic_uuid("antigravity-step", f"{cid}:{idx}")
        text = _format_step_text(msg, include_tools=bool(msg.tools))

        is_user = msg.role == "user"
        traj_ref = _pb_field_str(1, tid)
        if idx > 0:
            traj_ref += _pb_field_varint(2, idx)
        traj_ref += _pb_field_varint(3, 1 if is_user else 2)
        traj_ref += _pb_field_str(4, cid)

        if is_user:
            last_user_sec, last_user_nanos, last_user_sql = s_sec, s_nanos, s_sql
            last_user_step_idx = idx
            user_bodies.append(text)
            if not first_user_preview:
                first_user_preview = re.sub(r"\s+", " ", text).strip()[:200]

            step_meta = (
                _pb_field_bytes(1, ts_pb)
                + _pb_field_varint(3, 4)
                + _pb_field_str(12, step_uuid)
                + _pb_field_bytes(20, traj_ref)
            )
            step_19 = (
                _pb_field_str(2, text)
                + _pb_field_bytes(3, _pb_field_str(1, text))
                + _pb_field_bytes(4, b"")
            )
            step_pay = (
                _pb_field_varint(1, 14)
                + _pb_field_varint(4, 3)
                + _pb_field_bytes(5, step_meta)
                + _pb_field_bytes(19, step_19)
            )
            step_rows.append((idx, 14, 3, step_meta, step_pay))
            transcript_rows.append(
                {
                    "step_index": idx,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": s_iso,
                    "content": text,
                }
            )
        else:
            agent_bodies.append(text)
            reasoning_text = ""
            if msg.reasoning:
                reasoning_text = "\n\n".join(r.strip() for r in msg.reasoning if r.strip())

            step_meta = (
                _pb_field_bytes(1, ts_pb)
                + _pb_field_varint(3, 2)
                + _pb_field_bytes(6, ts_pb)
                + _pb_field_bytes(7, ts_pb)
                + _pb_field_bytes(8, ts_pb)
                + _pb_field_str(12, step_uuid)
                + _pb_field_bytes(20, traj_ref)
                + _pb_field_bytes(32, ts_pb)
            )
            resp_msg = _pb_field_str(1, text)
            if reasoning_text:
                resp_msg += _pb_field_str(3, reasoning_text)
            resp_msg += _pb_field_str(8, text)
            step_pay = (
                _pb_field_varint(1, 15)
                + _pb_field_varint(4, 3)
                + _pb_field_bytes(5, step_meta)
                + _pb_field_bytes(20, resp_msg)
            )
            step_rows.append((idx, 15, 3, step_meta, step_pay))
            rec: dict = {
                "step_index": idx,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": s_iso,
                "content": text,
            }
            if msg.model or prep.target_model:
                rec["model"] = msg.model or prep.target_model
            if reasoning_text:
                rec["thinking"] = reasoning_text
            transcript_rows.append(rec)

    title = prep.title
    preview = title or first_user_preview or f"Imported from {prep.source_harness}"

    _write_conv_sqlite(
        conv_db_path,
        cid=cid,
        tid=tid,
        traj_meta_blob=traj_meta_blob,
        step_rows=step_rows,
    )

    ann_dir = ag_root / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)
    view_sec, view_nanos = max(u_sec, c_sec), u_nanos
    ann_text = f'title:"{_pbtxt_escape(title)}"  last_user_view_time:{{seconds:{view_sec}  nanos:{view_nanos}}}\n'
    (ann_dir / f"{cid}.pbtxt").write_text(ann_text, encoding="utf-8")

    logs_dir = ag_root / "brain" / cid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in transcript_rows) + "\n",
        encoding="utf-8",
    )

    ann_pb = _pb_field_str(1, title) + _pb_field_bytes(7, _pb_timestamp(view_sec, view_nanos))
    raw_summary = (
        _pb_field_str(1, title)
        + _pb_field_varint(2, len(step_rows))
        + _pb_field_bytes(3, _pb_timestamp(u_sec, u_nanos))
        + _pb_field_str(4, tid)
        + _pb_field_varint(5, 1)
        + _pb_field_bytes(7, _pb_timestamp(c_sec, c_nanos))
    )
    if ws_info_pb:
        raw_summary += _pb_field_bytes(9, ws_info_pb)
    raw_summary += _pb_field_bytes(10, _pb_timestamp(last_user_sec, last_user_nanos))
    raw_summary += _pb_field_bytes(15, ann_pb)
    if last_user_step_idx >= 0:
        raw_summary += _pb_field_varint(16, last_user_step_idx)
    raw_summary += _pb_field_bytes(17, traj_meta_blob)
    raw_summary += _pb_field_varint(22, 4)
    raw_summary += _pb_field_varint(28, 4)

    if summaries_conn is not None:
        ws_uris_str = json.dumps([file_uri]) if file_uri else ""
        row_map = {
            "conversation_id": cid,
            "title": title,
            "preview": preview,
            "step_count": len(step_rows),
            "last_modified_time": u_sql,
            "workspace_uris": ws_uris_str,
            "status": "CASCADE_RUN_STATUS_IDLE",
            "source": "",
            "project_id": project_id,
            "agent_name": "",
            "parent_conversation_id": "",
            "nesting_depth": 0,
            "battle_id": "",
            "winning_conversation_id": "",
            "not_fully_idle": 0,
            "killed": 0,
            "last_user_input_time": last_user_sql,
            "last_user_input_step_index": last_user_step_idx,
            "app_data_dir": "antigravity",
            "raw_summary": raw_summary,
            "group_id": "",
        }
        cols = [c for c in row_map if c in summary_cols]
        placeholders = ", ".join("?" for _ in cols)
        col_sql = ", ".join(cols)
        summaries_conn.execute(
            f"INSERT OR REPLACE INTO conversation_summaries ({col_sql}) VALUES ({placeholders})",
            [row_map[c] for c in cols],
        )
        if has_fts:
            try:
                summaries_conn.execute(
                    "DELETE FROM conversations_fts WHERE conversation_id = ?",
                    (cid,),
                )
                proj_name = proj_label or (Path(prep.cwd).name if prep.cwd else "")
                u_ns = int(u_sec) * 1_000_000_000 + int(u_nanos)
                summaries_conn.execute(
                    """
                    INSERT INTO conversations_fts (
                        conversation_id, chunk_index, chunk_first_step, chunk_last_step,
                        last_modified_time, step_count, last_step_created_at, archived,
                        user_step_byte_offsets, agent_step_byte_offsets,
                        title, workspace, project, user_body, agent_body
                    ) VALUES (?, -1, 0, 0, ?, ?, ?, 0, '', '', ?, ?, ?, '', '')
                    """,
                    (cid, u_ns, len(step_rows), u_ns, title, proj_name, proj_name),
                )
                summaries_conn.execute(
                    """
                    INSERT INTO conversations_fts (
                        conversation_id, chunk_index, chunk_first_step, chunk_last_step,
                        last_modified_time, step_count, last_step_created_at, archived,
                        user_step_byte_offsets, agent_step_byte_offsets,
                        title, workspace, project, user_body, agent_body
                    ) VALUES (?, 0, 0, ?, 0, 0, 0, 0, '', '', '', '', '', ?, ?)
                    """,
                    (
                        cid,
                        max(0, len(step_rows) - 1),
                        "\n".join(user_bodies),
                        "\n".join(agent_bodies),
                    ),
                )
            except Exception:
                pass

    status = "overwritten" if (existed_on_disk or existed) else "imported"
    return status, cid, str(conv_db_path), len(kept), raw_summary


def _create_via_agy_cli(
    session: Session,
    *,
    agy_bin: str = "agy",
    model: Optional[str] = None,
    project: Optional[str] = None,
    max_context_chars: int = 24000,
) -> Optional[str]:
    cmd = [
        agy_bin,
        "--app_data_dir",
        "antigravity",
        "-p",
        _build_seed_prompt(session, max_chars=max_context_chars),
        "--output-format",
        "json",
        "--disable-slash-commands",
    ]
    if model:
        cmd.extend(["--model", model])
    if project:
        cmd.extend(["--project", project])
    run_cwd: Optional[str] = None
    if session.cwd and os.path.isdir(session.cwd):
        cmd.extend(["--add-dir", session.cwd])
        run_cwd = session.cwd
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=run_cwd)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"agy exited {proc.returncode}")
    try:
        parsed = json.loads(proc.stdout)
        return parsed.get("conversation_id") or parsed.get("conversationId") or parsed.get("session_id")
    except Exception:
        return None


def _finalize_cli_conversation(ag_root: Path, cid: str, session: Session) -> None:
    if not cid:
        return
    title = re.sub(r"\s+", " ", (session.title or "").strip()) or f"Imported {session.source_harness}"
    sec = int(time.time())
    ann_dir = ag_root / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)
    ann_path = ann_dir / f"{cid}.pbtxt"
    if not ann_path.exists():
        ann_path.write_text(
            f'title:"{_pbtxt_escape(title)}"  last_user_view_time:{{seconds:{sec}  nanos:0}}\n',
            encoding="utf-8",
        )
    cs_db = ag_root / "conversation_summaries.db"
    if cs_db.exists():
        try:
            conn = sqlite3.connect(str(cs_db), timeout=10.0)
            conn.execute(
                """
                UPDATE conversation_summaries
                SET title = CASE WHEN title = '' THEN ? ELSE title END,
                    source = '',
                    app_data_dir = 'antigravity'
                WHERE conversation_id = ?
                """,
                (title, cid),
            )
            conn.commit()
            conn.close()
        except Exception:
            pass


class AntigravityAdapter(HarnessAdapter):
    name = "antigravity"
    aliases = ("agy",)
    display_name = "Antigravity (agy)"
    can_read = True
    can_write = True

    def detect(self) -> HarnessStatus:
        roots = discover_antigravity_roots()
        binary = find_binary("agy")
        conv_ids: set[str] = set()
        for r in roots:
            brain = r / "brain"
            if brain.exists():
                for tf in brain.glob("*/.system_generated/logs/transcript.jsonl"):
                    conv_ids.add(tf.parent.parent.parent.name)
        installed = bool(roots) or binary is not None
        return HarnessStatus(
            name=self.name,
            display_name=self.display_name,
            installed=installed,
            can_read=True,
            can_write=True,
            session_count=len(conv_ids),
            locations=[str(r) for r in roots],
            binary=binary,
        )

    def load_sessions(self, options: LoadOptions) -> list[Session]:
        if options.source and options.source.is_file():
            cid = options.source.parent.parent.parent.name
            sess = _parse_antigravity_transcript(
                options.source,
                conversation_id=cid,
                summary_meta=None,
                options=options,
                app_data_dir=options.source.parent,
            )
            return filter_sessions([sess] if sess else [], options)

        roots = discover_antigravity_roots(options.source)
        seen_ids: set[str] = set()
        sessions: list[Session] = []

        for root in roots:
            summaries = _load_summaries_map(root)
            brain_dir = root / "brain"
            if not brain_dir.exists():
                continue
            for conv_dir in sorted(brain_dir.iterdir()):
                if not conv_dir.is_dir():
                    continue
                cid = conv_dir.name
                if cid in seen_ids:
                    continue
                logs_dir = conv_dir / ".system_generated" / "logs"
                tf = logs_dir / "transcript.jsonl"
                if not tf.exists():
                    tf = logs_dir / "transcript_full.jsonl"
                if not tf.exists():
                    continue
                sess = _parse_antigravity_transcript(
                    tf,
                    conversation_id=cid,
                    summary_meta=summaries.get(cid),
                    options=options,
                    app_data_dir=root,
                )
                if sess:
                    seen_ids.add(cid)
                    sessions.append(sess)

        return filter_sessions(sessions, options)

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        mode = options.mode or "local"
        bundle_dir = options.target or DEFAULT_AGY_BUNDLE_DIR
        model = options.model or "flash"
        prepared = prepare_sessions_for_target(
            sessions,
            self.name,
            options,
            allow_empty_fallback=(mode == "local"),
        )
        results: list[ImportResult] = []

        if mode == "local":
            target = options.target
            if target is not None:
                ag_root = target.parent if target.name == "conversation_summaries.db" else target
            else:
                ag_root = DEFAULT_AGY_DIR

            ag_running = (
                ag_root.resolve() == DEFAULT_AGY_DIR.resolve()
                and is_app_process_running(("Antigravity.app", "language_server_macos"))
            )
            running_note = (
                " [Antigravity is open: Quit Antigravity (Cmd+Q) and re-import with Overwrite if sidebar doesn't show it]"
                if ag_running
                else ""
            )

            cs_db_path = ag_root / "conversation_summaries.db"
            pb_path = ag_root / "agyhub_summaries_proto.pb"
            summaries_conn: Optional[sqlite3.Connection] = None
            summary_cols: set[str] = set()
            has_fts = False
            pb_entries: Optional[set[str]] = None

            if pb_path.exists():
                try:
                    pb_entries = {
                        _pb_extract_first_string_payload(chunk)
                        for fn, wt, chunk in _pb_read_fields(pb_path.read_bytes())
                        if fn == 1 and wt == 2
                    }
                except Exception:
                    pb_entries = None

            if not options.dry_run:
                ag_root.mkdir(parents=True, exist_ok=True)
                if options.backup and cs_db_path.exists():
                    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    bak_path = cs_db_path.parent / f"{cs_db_path.name}.bak-{ts}"
                    src_conn = sqlite3.connect(f"file:{cs_db_path}?mode=ro", uri=True, timeout=30.0)
                    dst_conn = sqlite3.connect(str(bak_path))
                    try:
                        src_conn.backup(dst_conn)
                    finally:
                        dst_conn.close()
                        src_conn.close()
                summaries_conn = sqlite3.connect(str(cs_db_path), timeout=30.0)
                summary_cols = _ensure_conversation_summaries_schema(summaries_conn)
                has_fts = bool(
                    summaries_conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversations_fts'"
                    ).fetchone()
                )

            pb_upserts: dict[str, bytes] = {}
            try:
                for prep in prepared:
                    try:
                        status, cid, detail, count, raw_summary = _import_session_to_local_store(
                            prep,
                            ag_root=ag_root,
                            options=options,
                            summaries_conn=summaries_conn,
                            summary_cols=summary_cols,
                            has_fts=has_fts,
                            pb_entries=pb_entries,
                        )
                        if raw_summary is not None:
                            pb_upserts[cid] = raw_summary
                        results.append(
                            ImportResult(
                                target_harness=self.name,
                                source_harness=prep.source_harness,
                                session_id=prep.session_id,
                                target_id=cid,
                                title=prep.title,
                                status=status,
                                message_count=count,
                                detail=f"{detail}{running_note}" if status in ("imported", "overwritten") else detail,
                            )
                        )
                    except Exception as exc:
                        results.append(
                            ImportResult(
                                target_harness=self.name,
                                source_harness=prep.source_harness,
                                session_id=prep.session_id,
                                target_id="",
                                title=prep.title,
                                status="error",
                                error=str(exc),
                            )
                        )
                if summaries_conn is not None:
                    summaries_conn.commit()
                if pb_upserts and not options.dry_run:
                    _upsert_agyhub_summaries_pb(ag_root, pb_upserts, do_backup=options.backup)
            finally:
                if summaries_conn is not None:
                    summaries_conn.close()
            return results

        norm_sessions = [
            Session(
                session_id=p.session_id,
                source_harness=p.source_harness,
                title=p.title,
                created_at=p.created_at,
                updated_at=p.updated_at,
                cwd=p.cwd,
                model=p.target_model,
                model_provider=p.target_provider_id,
                originator=p.source.originator,
                cli_version=p.source.cli_version,
                source_files=p.source.source_files,
                messages=p.messages,
                notices=p.source.notices,
                metadata=p.source.metadata,
            )
            for p in prepared
        ]

        if mode == "bundle":
            if options.dry_run:
                for s in norm_sessions:
                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=s.source_harness,
                            session_id=s.session_id,
                            target_id=s.session_id,
                            title=s.title,
                            status="dry_run",
                            message_count=len(s.messages),
                            detail=str(bundle_dir),
                        )
                    )
                return results

            exported = export_sessions(norm_sessions, bundle_dir, fmt="md", write_index=True)
            for s, row in zip(norm_sessions, exported):
                results.append(
                    ImportResult(
                        target_harness=self.name,
                        source_harness=s.source_harness,
                        session_id=s.session_id,
                        target_id=s.session_id,
                        title=s.title,
                        status="bundled",
                        message_count=len(s.messages),
                        detail=row["files"][0] if row["files"] else str(bundle_dir),
                    )
                )
            return results

        if mode == "api":
            addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
            tok = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
            proj = options.project_id or os.environ.get("ANTIGRAVITY_PROJECT_ID") or None
            if not options.dry_run and (not addr or not tok):
                raise RuntimeError(
                    "ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN are required for --mode api "
                    "(or use --mode local / --mode cli / --mode bundle)."
                )
            for s in norm_sessions:
                if options.dry_run:
                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=s.source_harness,
                            session_id=s.session_id,
                            target_id="",
                            title=s.title,
                            status="dry_run",
                            message_count=len(s.messages),
                            detail="ConversationService/CreateConversation",
                        )
                    )
                    continue
                try:
                    cid = _create_via_conversation_service(
                        s,
                        ls_address=addr,
                        csrf_token=tok,
                        model=model,
                        project_id=proj,
                        empty=options.empty,
                        max_context_chars=options.max_context_chars,
                    )
                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=s.source_harness,
                            session_id=s.session_id,
                            target_id=cid,
                            title=s.title,
                            status="imported",
                            message_count=len(s.messages),
                            detail=cid,
                        )
                    )
                except (urllib.error.URLError, Exception) as exc:
                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=s.source_harness,
                            session_id=s.session_id,
                            target_id="",
                            title=s.title,
                            status="error",
                            error=str(exc),
                        )
                    )
            return results

        if mode == "cli":
            agy_bin = find_binary("agy") or "agy"
            explicit_model = (options.model or "").strip() or None
            cli_model: Optional[str] = explicit_model or "Gemini 3.8 Flash"
            for s in norm_sessions:
                if options.dry_run:
                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=s.source_harness,
                            session_id=s.session_id,
                            target_id="",
                            title=s.title,
                            status="dry_run",
                            message_count=len(s.messages),
                            detail=f"{agy_bin} --app_data_dir antigravity (--model {cli_model})",
                        )
                    )
                    continue
                try:
                    try:
                        cid = _create_via_agy_cli(
                            s,
                            agy_bin=agy_bin,
                            model=cli_model,
                            project=options.project_id,
                            max_context_chars=options.max_context_chars,
                        )
                    except RuntimeError as exc:
                        if explicit_model is None and "not recognized" in str(exc).lower():
                            cid = _create_via_agy_cli(
                                s,
                                agy_bin=agy_bin,
                                model=None,
                                project=options.project_id,
                                max_context_chars=options.max_context_chars,
                            )
                        else:
                            raise
                    if cid:
                        _finalize_cli_conversation(DEFAULT_AGY_DIR, cid, s)
                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=s.source_harness,
                            session_id=s.session_id,
                            target_id=cid or "",
                            title=s.title,
                            status="imported",
                            message_count=len(s.messages),
                            detail=cid or "agy -p",
                        )
                    )
                except Exception as exc:
                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=s.source_harness,
                            session_id=s.session_id,
                            target_id="",
                            title=s.title,
                            status="error",
                            error=str(exc),
                        )
                    )
            return results

        raise ValueError(f"Unsupported antigravity import mode: {mode}")

    def delete_sessions(self, sessions: list[Session], options: DeleteOptions) -> list[DeleteResult]:
        if options.target is not None:
            t = options.target
            if t.is_file():
                resolved_root: Optional[Path] = None
                for parent in t.parents:
                    if parent.name == "brain" and parent.parent.exists():
                        resolved_root = parent.parent
                        break
                roots = [resolved_root or t.parent]
            else:
                roots = [t]
        else:
            roots = list(discover_antigravity_roots())
            seen_roots = {r.resolve() for r in roots if r.exists()}
            for s in sessions:
                for sf in s.source_files:
                    p = Path(sf.file_path)
                    for parent in p.parents:
                        if parent.name == "brain" and parent.parent.exists():
                            cand = parent.parent
                            if cand.resolve() not in seen_roots:
                                seen_roots.add(cand.resolve())
                                roots.append(cand)
                            break

        results: list[DeleteResult] = []
        results_by_sid: dict[str, list[DeleteResult]] = {}
        db_cleanup: dict[Path, set[str]] = {}
        pb_cleanup: dict[Path, set[str]] = {}

        for s in sessions:
            cid = s.session_id
            targets: list[Path] = []
            matched_roots: list[Path] = []
            seen: set[Path] = set()

            for root in roots:
                if not root.exists():
                    continue
                root_matched = False
                candidates = [
                    root / "brain" / cid,
                    root / "conversations" / f"{cid}.pb",
                    root / "conversations" / f"{cid}.db",
                    root / "conversations" / f"{cid}.db-wal",
                    root / "conversations" / f"{cid}.db-shm",
                    root / "annotations" / f"{cid}.pbtxt",
                ]
                for c in candidates:
                    if c.exists():
                        rp = c.resolve()
                        if rp not in seen:
                            seen.add(rp)
                            targets.append(c)
                        root_matched = True

                summary_db = root / "conversation_summaries.db"
                if summary_db.exists():
                    try:
                        conn = sqlite3.connect(f"file:{summary_db}?mode=ro", uri=True, timeout=10.0)
                        try:
                            tables = {
                                r[0]
                                for r in conn.execute(
                                    "SELECT name FROM sqlite_master WHERE type='table'"
                                )
                            }
                            if "conversation_summaries" in tables and conn.execute(
                                "SELECT 1 FROM conversation_summaries WHERE conversation_id = ?",
                                (cid,),
                            ).fetchone():
                                root_matched = True
                            elif "conversations_fts" in tables and conn.execute(
                                "SELECT 1 FROM conversations_fts WHERE conversation_id = ?",
                                (cid,),
                            ).fetchone():
                                root_matched = True
                        finally:
                            conn.close()
                    except Exception:
                        pass

                if root_matched:
                    matched_roots.append(root)

            if not targets and not matched_roots:
                results.append(
                    DeleteResult(
                        harness=self.name,
                        session_id=cid,
                        title=s.title,
                        status="not_found",
                        detail=", ".join(str(r) for r in roots) or str(DEFAULT_AGY_DIR),
                    )
                )
                continue

            if options.dry_run:
                removed_paths = [str(p) for p in targets]
                detail_parts = list(removed_paths)
                for r in matched_roots:
                    sdb = r / "conversation_summaries.db"
                    if sdb.exists():
                        detail_parts.append(str(sdb))
                results.append(
                    DeleteResult(
                        harness=self.name,
                        session_id=cid,
                        title=s.title,
                        status="dry_run",
                        detail=", ".join(detail_parts),
                        removed_paths=removed_paths,
                    )
                )
                continue

            removed_paths = []
            modes: set[str] = set()
            errs: list[str] = []
            for p in targets:
                try:
                    ok, mode = remove_path(p, permanent=options.permanent, trash_dir=options.trash_dir)
                    if ok:
                        removed_paths.append(str(p))
                        modes.add(mode)
                except Exception as exc:
                    errs.append(f"{p}: {exc}")

            for r in matched_roots:
                sdb = r / "conversation_summaries.db"
                if sdb.exists():
                    db_cleanup.setdefault(sdb, set()).add(cid)
                pb = r / "agyhub_summaries_proto.pb"
                if pb.exists():
                    pb_cleanup.setdefault(r, set()).add(cid)

            if errs:
                res = DeleteResult(
                    harness=self.name,
                    session_id=cid,
                    title=s.title,
                    status="error",
                    detail=", ".join(removed_paths) or ", ".join(str(r) for r in matched_roots),
                    removed_paths=removed_paths,
                    error="; ".join(errs),
                )
            else:
                status = "trashed" if "trashed" in modes else "deleted"
                res = DeleteResult(
                    harness=self.name,
                    session_id=cid,
                    title=s.title,
                    status=status,
                    detail=", ".join(removed_paths) or ", ".join(str(r) for r in matched_roots),
                    removed_paths=removed_paths,
                )
            results.append(res)
            results_by_sid.setdefault(cid, []).append(res)

        for sdb, cids in db_cleanup.items():
            try:
                if options.backup:
                    from .t3 import backup_sqlite_db
                    backup_sqlite_db(sdb)
                conn = sqlite3.connect(str(sdb), timeout=15.0)
                conn.execute("PRAGMA busy_timeout = 10000")
                try:
                    tables = {
                        r[0]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
                    parent_cols: set[str] = set()
                    if "conversation_parents" in tables:
                        parent_cols = {
                            r[1] for r in conn.execute("PRAGMA table_info(conversation_parents)")
                        }
                    with conn:
                        for cid in cids:
                            if "conversation_summaries" in tables:
                                conn.execute(
                                    "DELETE FROM conversation_summaries WHERE conversation_id = ?",
                                    (cid,),
                                )
                            if "conversations_fts" in tables:
                                conn.execute(
                                    "DELETE FROM conversations_fts WHERE conversation_id = ?",
                                    (cid,),
                                )
                            if "conversation_parents" in tables:
                                if {"conversation_id", "parent_id"}.issubset(parent_cols):
                                    conn.execute(
                                        "DELETE FROM conversation_parents WHERE conversation_id = ? OR parent_id = ?",
                                        (cid, cid),
                                    )
                                elif "conversation_id" in parent_cols:
                                    conn.execute(
                                        "DELETE FROM conversation_parents WHERE conversation_id = ?",
                                        (cid,),
                                    )
                finally:
                    conn.close()
            except Exception as exc:
                err_msg = f"Failed to clean {sdb.name}: {exc}"
                for cid in cids:
                    for res in results_by_sid.get(cid, []):
                        res.status = "error"
                        res.error = f"{res.error}; {err_msg}" if res.error else err_msg

        for ag_root, cids in pb_cleanup.items():
            try:
                _tombstone_agyhub_summaries_pb(ag_root, cids, do_backup=options.backup)
            except Exception as exc:
                err_msg = f"Failed to update agyhub_summaries_proto.pb: {exc}"
                for cid in cids:
                    for res in results_by_sid.get(cid, []):
                        res.status = "error"
                        res.error = f"{res.error}; {err_msg}" if res.error else err_msg

        return results
