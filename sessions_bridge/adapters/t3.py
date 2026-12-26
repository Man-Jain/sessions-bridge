from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..import_pipeline import (
    PreparedSession,
    is_app_process_running,
    is_non_project_cwd,
    is_path_within_workspace,
    prepare_sessions_for_target,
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


DEFAULT_T3_DB = Path.home() / ".t3" / "userdata" / "statev2.sqlite"


def backup_sqlite_db(db_path: Path, backup_dir: Optional[Path] = None) -> Path:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest_dir = backup_dir or db_path.parent
    dest_dir.mkdir(parents=True, exist_ok=True)
    backup_path = dest_dir / f"{db_path.name}.bak-{ts}"
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
    dst = sqlite3.connect(str(backup_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return backup_path


def _append_project_created_event(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    title: str,
    workspace_root: str,
    occurred_at: str,
    col_cache: Optional[dict[str, set[str]]] = None,
) -> Optional[int]:
    if not _has_table(conn, "orchestration_events"):
        return None
    payload = {
        "projectId": project_id,
        "title": title,
        "workspaceRoot": workspace_root,
        "defaultModelSelection": None,
        "faviconPath": None,
        "projectIcon": None,
        "scripts": [],
        "createdAt": occurred_at,
        "updatedAt": occurred_at,
    }
    return _insert_row(
        conn,
        "orchestration_events",
        {
            "event_id": f"sessions-bridge:project:{project_id}:created",
            "aggregate_kind": "project",
            "stream_id": project_id,
            "stream_version": 0,
            "event_type": "project.created",
            "occurred_at": occurred_at,
            "command_id": None,
            "causation_event_id": None,
            "correlation_id": None,
            "actor_kind": "server",
            "payload_json": json.dumps(payload, ensure_ascii=False),
            "metadata_json": "{}",
            "application_event_version": 2,
        },
        cache=col_cache,
        or_clause="IGNORE",
    )


def _resolve_project_id(
    conn: sqlite3.Connection,
    cwd: str,
    explicit_project_id: Optional[str] = None,
    *,
    create_if_missing: bool = True,
    col_cache: Optional[dict[str, set[str]]] = None,
) -> tuple[str, str, int]:
    if explicit_project_id:
        row = conn.execute(
            "SELECT project_id, workspace_root FROM projection_projects WHERE project_id = ? AND deleted_at IS NULL",
            (explicit_project_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"T3 project_id not found: {explicit_project_id}")
        return row[0], str(row[1] or ""), 0

    projects = conn.execute(
        "SELECT project_id, title, workspace_root FROM projection_projects WHERE deleted_at IS NULL"
    ).fetchall()

    candidate_root = resolve_project_workspace_root(cwd) if cwd else ""
    if cwd and not is_non_project_cwd(cwd):
        matches: list[tuple[int, str, str]] = []
        for pid, title, root in projects:
            if not root or title == "No project" or is_non_project_cwd(root):
                continue
            if is_path_within_workspace(cwd, root) or (
                candidate_root and is_path_within_workspace(candidate_root, root)
            ):
                matches.append((len(os.path.normpath(root)), pid, str(root)))
        if matches:
            matches.sort(reverse=True)
            return matches[0][1], matches[0][2], 0

        if candidate_root and not is_non_project_cwd(candidate_root) and os.path.isdir(candidate_root):
            new_pid = deterministic_uuid("t3-project", candidate_root)
            proj_title = Path(candidate_root).name or candidate_root
            seq = 0
            if create_if_missing:
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                existing_row = conn.execute(
                    "SELECT deleted_at FROM projection_projects WHERE project_id = ?",
                    (new_pid,),
                ).fetchone()
                if existing_row is None:
                    _insert_row(
                        conn,
                        "projection_projects",
                        {
                            "project_id": new_pid,
                            "title": proj_title,
                            "workspace_root": candidate_root,
                            "default_model_id": None,
                            "default_model_selection_json": None,
                            "scripts_json": "[]",
                            "created_at": now_iso,
                            "updated_at": now_iso,
                            "deleted_at": None,
                        },
                        cache=col_cache,
                    )
                    seq = (
                        _append_project_created_event(
                            conn,
                            project_id=new_pid,
                            title=proj_title,
                            workspace_root=candidate_root,
                            occurred_at=now_iso,
                            col_cache=col_cache,
                        )
                        or 0
                    )
                elif existing_row[0] is not None:
                    conn.execute(
                        "UPDATE projection_projects SET deleted_at = NULL, updated_at = ? WHERE project_id = ?",
                        (now_iso, new_pid),
                    )
            return new_pid, candidate_root, seq

    for pid, title, root in projects:
        if title == "No project" or (root and root.endswith("/.t3/scratch")):
            return pid, str(root or ""), 0

    if projects:
        return projects[0][0], str(projects[0][2] or ""), 0

    fallback_id = "import-default-project"
    fallback_root = str(Path.home() / ".t3" / "scratch")
    if create_if_missing:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        _insert_row(
            conn,
            "projection_projects",
            {
                "project_id": fallback_id,
                "title": "No project",
                "workspace_root": fallback_root,
                "scripts_json": "[]",
                "created_at": now_iso,
                "updated_at": now_iso,
            },
            cache=col_cache,
        )
    return fallback_id, fallback_root, 0


def _delete_existing_thread(conn: sqlite3.Connection, thread_id: str) -> None:
    tables_with_thread_id = [
        "orchestration_v2_turn_item_positions",
        "orchestration_v2_projection_turn_item_ordinal_buckets",
        "orchestration_v2_projection_turn_item_counts",
        "orchestration_v2_projection_thread_item_counts",
        "orchestration_v2_projection_turn_items",
        "orchestration_v2_projection_messages",
        "orchestration_v2_projection_context_handoffs",
        "orchestration_v2_projection_nodes",
        "orchestration_v2_projection_run_attempts",
        "orchestration_v2_projection_runs",
        "orchestration_v2_projection_provider_sessions",
        "orchestration_v2_projection_provider_threads",
        "orchestration_v2_projection_attachments",
        "orchestration_v2_projection_threads",
        "orchestration_v2_events",
        "provider_session_runtime",
    ]
    existing_tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    for tbl in tables_with_thread_id:
        if tbl in existing_tables:
            conn.execute(f'DELETE FROM "{tbl}" WHERE thread_id = ?', (thread_id,))
    if "orchestration_v2_projection_context_transfers" in existing_tables:
        conn.execute(
            "DELETE FROM orchestration_v2_projection_context_transfers WHERE source_thread_id = ? OR target_thread_id = ?",
            (thread_id, thread_id),
        )
    if "orchestration_events" in existing_tables:
        conn.execute(
            "DELETE FROM orchestration_events WHERE aggregate_kind = 'thread' AND stream_id = ?",
            (thread_id,),
        )


def _format_message_text(msg: ChatMessage) -> str:
    parts: list[str] = []
    if msg.tools:
        for t in msg.tools:
            snippet = t.content if len(t.content) <= 1000 else t.content[:1000] + "\n... [truncated]"
            parts.append(f"[{t.kind} {t.name}]\n{snippet}")
    if msg.text:
        parts.append(msg.text)
    return "\n\n".join(parts).strip()


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (table_name,),
        ).fetchone()
    )


def _table_columns(
    conn: sqlite3.Connection,
    table_name: str,
    cache: Optional[dict[str, set[str]]] = None,
) -> set[str]:
    if cache is not None and table_name in cache:
        return cache[table_name]
    cols = {row[1] for row in conn.execute(f'PRAGMA table_info("{table_name}")')}
    if cache is not None:
        cache[table_name] = cols
    return cols


def _insert_row(
    conn: sqlite3.Connection,
    table_name: str,
    values: dict[str, object],
    *,
    cache: Optional[dict[str, set[str]]] = None,
    or_clause: str = "",
) -> int:
    cols = _table_columns(conn, table_name, cache=cache)
    filtered = [(k, v) for k, v in values.items() if k in cols]
    if not filtered:
        raise sqlite3.OperationalError(f"Table {table_name} has none of the expected columns")
    col_sql = ", ".join(f'"{k}"' for k, _ in filtered)
    ph_sql = ", ".join("?" for _ in filtered)
    prefix = f"INSERT OR {or_clause}" if or_clause else "INSERT"
    cur = conn.execute(
        f'{prefix} INTO "{table_name}" ({col_sql}) VALUES ({ph_sql})',
        [v for _, v in filtered],
    )
    return int(cur.lastrowid or 0)


def _append_orchestration_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    thread_id: str,
    stream_version: int,
    event_type: str,
    occurred_at: str,
    actor_kind: str,
    payload: dict,
    provider_instance_id: Optional[str] = None,
    col_cache: Optional[dict[str, set[str]]] = None,
) -> Optional[int]:
    if not _has_table(conn, "orchestration_events"):
        return None
    meta = {"providerInstanceId": provider_instance_id} if provider_instance_id else {}
    return _insert_row(
        conn,
        "orchestration_events",
        {
            "event_id": event_id,
            "aggregate_kind": "thread",
            "stream_id": thread_id,
            "stream_version": stream_version,
            "event_type": event_type,
            "occurred_at": occurred_at,
            "command_id": None,
            "causation_event_id": None,
            "correlation_id": None,
            "actor_kind": actor_kind,
            "payload_json": json.dumps(payload, ensure_ascii=False),
            "metadata_json": json.dumps(meta, ensure_ascii=False),
            "application_event_version": 2,
        },
        cache=col_cache,
        or_clause="REPLACE",
    )


class T3Adapter(HarnessAdapter):
    name = "t3"
    aliases = ("t3-code", "t3code")
    display_name = "T3 Code (~/.t3)"
    can_read = True
    can_write = True

    def detect(self) -> HarnessStatus:
        db = DEFAULT_T3_DB
        binary = find_binary("t3")
        count: Optional[int] = None
        if db.exists():
            try:
                conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5.0)
                count = conn.execute(
                    "SELECT count(*) FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL"
                ).fetchone()[0]
                conn.close()
            except Exception:
                pass
        return HarnessStatus(
            name=self.name,
            display_name=self.display_name,
            installed=db.exists() or binary is not None,
            can_read=True,
            can_write=True,
            session_count=count,
            locations=[str(p) for p in (db,) if p.exists()],
            binary=binary,
        )

    def load_sessions(self, options: LoadOptions) -> list[Session]:
        db_path = options.source or DEFAULT_T3_DB
        if not db_path.exists():
            return []

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
        st = db_path.stat()
        sessions: list[Session] = []
        try:
            has_runtime_table = _has_table(conn, "provider_session_runtime")
            proj_roots = {
                pid: (root or "")
                for pid, root in conn.execute(
                    "SELECT project_id, workspace_root FROM projection_projects WHERE deleted_at IS NULL"
                )
            }
            thread_rows = conn.execute(
                """
                SELECT thread_id, project_id, title, default_provider, created_at, updated_at, payload_json
                FROM orchestration_v2_projection_threads
                WHERE deleted_at IS NULL
                ORDER BY updated_at DESC
                """
            ).fetchall()

            for tid, pid, title, default_provider, created_at, updated_at, payload_json in thread_rows:
                try:
                    tpayload = json.loads(payload_json) if payload_json else {}
                except Exception:
                    tpayload = {}

                lineage = tpayload.get("lineage") or {}
                if not options.include_subagents:
                    if (
                        lineage.get("relationshipToParent") == "subagent"
                        or lineage.get("sideChat") is True
                        or lineage.get("workflowStep") is True
                        or isinstance(tpayload.get("delegatedFrom"), dict)
                    ):
                        continue

                cwd = proj_roots.get(pid, "")
                # Check provider_session_runtime cwd if available
                rt_row = (
                    conn.execute(
                        "SELECT runtime_payload_json FROM provider_session_runtime WHERE thread_id = ?",
                        (tid,),
                    ).fetchone()
                    if has_runtime_table
                    else None
                )
                if rt_row and rt_row[0]:
                    try:
                        rt_payload = json.loads(rt_row[0])
                        rt_cwd = str(rt_payload.get("cwd") or "")
                        if rt_cwd:
                            is_transient_wt = (
                                "/.t3/worktrees/" in rt_cwd or "/.codex/worktrees/" in rt_cwd
                            )
                            if not (is_transient_wt and cwd and not is_non_project_cwd(cwd)):
                                cwd = rt_cwd
                    except Exception:
                        pass
                wt_path = tpayload.get("worktreePath")
                scratch_root = str(Path.home() / ".t3" / "scratch")
                if (not cwd or os.path.normpath(cwd) == os.path.normpath(scratch_root)) and isinstance(wt_path, str) and wt_path:
                    norm_wt = os.path.normpath(wt_path)
                    if not norm_wt.startswith(os.path.normpath(scratch_root) + "/") and os.path.isdir(norm_wt):
                        cwd = norm_wt

                model_sel = tpayload.get("modelSelection") or {}
                model = model_sel.get("model") if isinstance(model_sel, dict) else None

                messages: list[ChatMessage] = []
                msg_rows = conn.execute(
                    """
                    SELECT role, created_at, payload_json
                    FROM orchestration_v2_projection_messages
                    WHERE thread_id = ?
                    ORDER BY created_at ASC, rowid ASC
                    """,
                    (tid,),
                ).fetchall()

                for role, mts, mpj in msg_rows:
                    if role not in ("user", "assistant", "developer", "system"):
                        continue
                    if role in ("developer", "system") and not options.include_developer:
                        continue
                    try:
                        mp = json.loads(mpj)
                        raw_text = str(mp.get("text") or "")
                    except Exception:
                        raw_text = ""
                    text = (
                        raw_text
                        if options.keep_boilerplate
                        else strip_harness_boilerplate(raw_text, "t3")
                    )
                    if not text:
                        continue
                    messages.append(
                        ChatMessage(
                            role=role,
                            text=text,
                            raw_text=raw_text,
                            timestamp=normalize_iso_timestamp(mts),
                            model=model,
                        )
                    )

                if options.include_tools and messages:
                    tool_rows = conn.execute(
                        """
                        SELECT type, updated_at, payload_json
                        FROM orchestration_v2_projection_turn_items
                        WHERE thread_id = ? AND type NOT IN ('user_message', 'assistant_message')
                        ORDER BY ordinal ASC
                        """,
                        (tid,),
                    ).fetchall()
                    extra_tools: list[ToolEvent] = []
                    for ttype, tts, tpj in tool_rows:
                        try:
                            tp = json.loads(tpj)
                            body = tp.get("command") or tp.get("output") or tp.get("message") or tp.get("text") or tpj[:400]
                        except Exception:
                            body = tpj[:400]
                        extra_tools.append(
                            ToolEvent(
                                kind="call",
                                name=str(ttype),
                                call_id="",
                                content=str(body),
                                timestamp=normalize_iso_timestamp(tts),
                            )
                        )
                    if extra_tools:
                        # Attach to last assistant message
                        target_msg = next((m for m in reversed(messages) if m.role == "assistant"), messages[-1])
                        target_msg.tools.extend(extra_tools)

                if not messages:
                    continue

                sessions.append(
                    Session(
                        session_id=tid,
                        source_harness="t3",
                        title=title or derive_title(messages, f"T3 {tid[:8]}"),
                        created_at=normalize_iso_timestamp(created_at),
                        updated_at=normalize_iso_timestamp(updated_at),
                        cwd=cwd,
                        model=model,
                        model_provider=default_provider,
                        source_files=[
                            SourceFileInfo(
                                file_path=str(db_path),
                                size=st.st_size,
                                mtime_ms=int(st.st_mtime * 1000),
                            )
                        ],
                        messages=messages,
                        metadata={"project_id": pid},
                    )
                )
        finally:
            conn.close()

        return filter_sessions(sessions, options)

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        db_path = options.target or DEFAULT_T3_DB
        if not db_path.exists():
            raise FileNotFoundError(f"T3 database not found: {db_path}")

        prepared: list[PreparedSession] = prepare_sessions_for_target(
            sessions,
            self.name,
            options,
            allow_empty_fallback=False,
        )
        t3_running = (
            db_path.resolve() == DEFAULT_T3_DB.resolve()
            and is_app_process_running(("T3 Code",))
        )
        running_note = " (restart T3 Code to refresh sidebar)" if t3_running else ""

        if options.dry_run:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
            try:
                results: list[ImportResult] = []
                for prep in prepared:
                    thread_id = prep.target_id
                    exists = conn.execute(
                        "SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                        (thread_id,),
                    ).fetchone()
                    pid, _, _ = _resolve_project_id(
                        conn, prep.cwd, options.project_id, create_if_missing=False
                    )
                    status = "skipped_existing" if (exists and not options.overwrite) else "dry_run"
                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=prep.source_harness,
                            session_id=prep.session_id,
                            target_id=thread_id,
                            title=prep.title,
                            status=status,
                            message_count=len(prep.messages),
                            detail=f"project={pid}, provider={prep.target_driver}/{prep.target_model}",
                        )
                    )
                return results
            finally:
                conn.close()

        if options.backup:
            backup_sqlite_db(db_path)

        conn = sqlite3.connect(str(db_path), timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 10000")
        results: list[ImportResult] = []

        try:
            with conn:
                col_cache: dict[str, set[str]] = {}
                has_metadata_table = _has_table(conn, "orchestration_v2_projection_metadata")
                has_events_table = _has_table(conn, "orchestration_events")
                has_turn_item_positions = _has_table(conn, "orchestration_v2_turn_item_positions")
                max_event_seq = 0
                if has_events_table:
                    row_seq = conn.execute("SELECT COALESCE(MAX(sequence), 0) FROM orchestration_events").fetchone()
                    max_event_seq = int(row_seq[0] or 0) if row_seq else 0

                for prep in prepared:
                    thread_id = prep.target_id
                    exists = conn.execute(
                        "SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                        (thread_id,),
                    ).fetchone()
                    pid, proj_root, proj_seq = _resolve_project_id(
                        conn,
                        prep.cwd,
                        options.project_id,
                        create_if_missing=not (exists and not options.overwrite),
                        col_cache=col_cache,
                    )
                    if proj_seq:
                        max_event_seq = max(max_event_seq, proj_seq)

                    if exists and not options.overwrite:
                        results.append(
                            ImportResult(
                                target_harness=self.name,
                                source_harness=prep.source_harness,
                                session_id=prep.session_id,
                                target_id=thread_id,
                                title=prep.title,
                                status="skipped_existing",
                                message_count=len(prep.messages),
                                detail=f"project={pid}",
                            )
                        )
                        continue

                    if exists and options.overwrite:
                        _delete_existing_thread(conn, thread_id)

                    created_at = prep.created_at
                    updated_at = prep.updated_at
                    driver = prep.target_driver
                    provider_inst = prep.target_provider_id or driver
                    model_name = prep.target_model
                    scratch_root = os.path.normpath(str(Path.home() / ".t3" / "scratch"))
                    norm_cwd = os.path.normpath(prep.cwd) if prep.cwd else ""
                    if not norm_cwd or not os.path.isdir(norm_cwd):
                        worktree_path = None
                    elif proj_root and os.path.normpath(proj_root) == scratch_root:
                        worktree_path = norm_cwd if norm_cwd.startswith(scratch_root + "/") else None
                    elif proj_root and is_path_within_workspace(norm_cwd, proj_root):
                        worktree_path = None
                    elif is_non_project_cwd(norm_cwd):
                        worktree_path = None
                    else:
                        worktree_path = norm_cwd

                    thread_payload = {
                        "createdBy": "system",
                        "creationSource": "server",
                        "id": thread_id,
                        "projectId": pid,
                        "title": prep.title,
                        "providerInstanceId": provider_inst,
                        "modelSelection": {"instanceId": provider_inst, "model": model_name},
                        "runtimeMode": "full-access",
                        "interactionMode": "default",
                        "branch": None,
                        "worktreePath": worktree_path,
                        "pullRequests": [],
                        "activeProviderThreadId": None,
                        "historyOrigin": "v1_import",
                        "lineage": {
                            "parentThreadId": None,
                            "relationshipToParent": None,
                            "rootThreadId": thread_id,
                        },
                        "forkedFrom": None,
                        "createdAt": created_at,
                        "updatedAt": updated_at,
                        "archivedAt": None,
                        "settledOverride": None,
                        "settledAt": None,
                        "unsettledAt": None,
                        "snoozedUntil": None,
                        "snoozedAt": None,
                        "pinnedAt": None,
                        "pinOrderKey": None,
                        "activeOrderKey": None,
                        "lastVisitedAt": None,
                        "titleRegeneration": None,
                        "titleRenamed": False,
                        "deletedAt": None,
                    }

                    _insert_row(
                        conn,
                        "orchestration_v2_projection_threads",
                        {
                            "thread_id": thread_id,
                            "project_id": pid,
                            "title": prep.title,
                            "default_provider": driver,
                            "runtime_mode": "full-access",
                            "interaction_mode": "default",
                            "active_provider_thread_id": None,
                            "created_at": created_at,
                            "updated_at": updated_at,
                            "archived_at": None,
                            "deleted_at": None,
                            "payload_json": json.dumps(thread_payload, ensure_ascii=False),
                            "provider_instance_id": provider_inst,
                            "fork_run_ids_json": None,
                        },
                        cache=col_cache,
                    )

                    stream_ver = 0
                    seq = _append_orchestration_event(
                        conn,
                        event_id=f"sessions-bridge:thread:{thread_id}:created",
                        thread_id=thread_id,
                        stream_version=stream_ver,
                        event_type="thread.created",
                        occurred_at=created_at,
                        actor_kind="server",
                        payload=thread_payload,
                        provider_instance_id=provider_inst,
                        col_cache=col_cache,
                    )
                    if seq:
                        max_event_seq = max(max_event_seq, seq)
                    stream_ver += 1

                    ordinal = 0
                    if prep.dropped_count > 0:
                        ordinal += 1
                        notice_id = f"agent-session-import:v2:history-truncated:{thread_id}"
                        notice_payload = {
                            "id": notice_id,
                            "threadId": thread_id,
                            "runId": None,
                            "nodeId": None,
                            "providerThreadId": None,
                            "providerTurnId": None,
                            "nativeItemRef": None,
                            "parentItemId": None,
                            "ordinal": ordinal,
                            "status": "completed",
                            "title": None,
                            "startedAt": created_at,
                            "completedAt": created_at,
                            "updatedAt": created_at,
                            "type": "system_notice",
                            "message": (
                                f"{prep.dropped_count} earlier messages were not imported. "
                                "This thread keeps the first user message and the most recent history."
                            ),
                        }
                        _insert_row(
                            conn,
                            "orchestration_v2_projection_turn_items",
                            {
                                "turn_item_id": notice_id,
                                "thread_id": thread_id,
                                "run_id": None,
                                "node_id": None,
                                "provider_thread_id": None,
                                "provider_turn_id": None,
                                "parent_item_id": None,
                                "ordinal": ordinal,
                                "type": "system_notice",
                                "status": "completed",
                                "updated_at": created_at,
                                "payload_json": json.dumps(notice_payload, ensure_ascii=False),
                                "inline_work_output": 0,
                            },
                            cache=col_cache,
                        )
                        if has_turn_item_positions:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO orchestration_v2_turn_item_positions (thread_id, turn_item_id, ordinal)
                                VALUES (?, ?, ?)
                                """,
                                (thread_id, notice_id, ordinal),
                            )
                        seq = _append_orchestration_event(
                            conn,
                            event_id=f"sessions-bridge:turn-item:{notice_id}",
                            thread_id=thread_id,
                            stream_version=stream_ver,
                            event_type="turn-item.updated",
                            occurred_at=created_at,
                            actor_kind="server",
                            payload=notice_payload,
                            col_cache=col_cache,
                        )
                        if seq:
                            max_event_seq = max(max_event_seq, seq)
                        stream_ver += 1

                    for idx, msg in enumerate(prep.messages):
                        msg_ts = msg.timestamp or updated_at
                        msg_id = f"{thread_id}:{idx:06d}"
                        text = _format_message_text(msg)
                        created_by = "user" if msg.role == "user" else "agent"

                        msg_payload = {
                            "createdBy": created_by,
                            "creationSource": "server",
                            "id": msg_id,
                            "threadId": thread_id,
                            "runId": None,
                            "nodeId": None,
                            "role": msg.role,
                            "text": text,
                            "attachments": [],
                            "streaming": False,
                            "createdAt": msg_ts,
                            "updatedAt": msg_ts,
                        }
                        _insert_row(
                            conn,
                            "orchestration_v2_projection_messages",
                            {
                                "message_id": msg_id,
                                "thread_id": thread_id,
                                "run_id": None,
                                "node_id": None,
                                "role": msg.role,
                                "streaming": 0,
                                "created_at": msg_ts,
                                "updated_at": msg_ts,
                                "payload_json": json.dumps(msg_payload, ensure_ascii=False),
                                "search_text": None,
                                "cjk_bigrams": None,
                            },
                            cache=col_cache,
                        )
                        seq = _append_orchestration_event(
                            conn,
                            event_id=f"sessions-bridge:message:{msg_id}",
                            thread_id=thread_id,
                            stream_version=stream_ver,
                            event_type="message.updated",
                            occurred_at=msg_ts,
                            actor_kind="server",
                            payload=msg_payload,
                            col_cache=col_cache,
                        )
                        if seq:
                            max_event_seq = max(max_event_seq, seq)
                        stream_ver += 1

                        ordinal += 1
                        item_id = f"agent-session-import:v2:turn-item:{thread_id}:{idx:06d}"
                        item_type = "user_message" if msg.role == "user" else "assistant_message"
                        if msg.role == "user":
                            item_payload = {
                                "id": item_id,
                                "threadId": thread_id,
                                "runId": None,
                                "nodeId": None,
                                "providerThreadId": None,
                                "providerTurnId": None,
                                "nativeItemRef": None,
                                "parentItemId": None,
                                "ordinal": ordinal,
                                "status": "completed",
                                "title": None,
                                "startedAt": msg_ts,
                                "completedAt": msg_ts,
                                "updatedAt": msg_ts,
                                "createdBy": "user",
                                "creationSource": "server",
                                "type": "user_message",
                                "messageId": msg_id,
                                "inputIntent": "turn_start",
                                "text": text,
                                "attachments": [],
                            }
                        else:
                            item_payload = {
                                "id": item_id,
                                "threadId": thread_id,
                                "runId": None,
                                "nodeId": None,
                                "providerThreadId": None,
                                "providerTurnId": None,
                                "nativeItemRef": None,
                                "parentItemId": None,
                                "ordinal": ordinal,
                                "status": "completed",
                                "title": None,
                                "startedAt": msg_ts,
                                "completedAt": msg_ts,
                                "updatedAt": msg_ts,
                                "type": "assistant_message",
                                "messageId": msg_id,
                                "text": text,
                                "streaming": False,
                            }

                        _insert_row(
                            conn,
                            "orchestration_v2_projection_turn_items",
                            {
                                "turn_item_id": item_id,
                                "thread_id": thread_id,
                                "run_id": None,
                                "node_id": None,
                                "provider_thread_id": None,
                                "provider_turn_id": None,
                                "parent_item_id": None,
                                "ordinal": ordinal,
                                "type": item_type,
                                "status": "completed",
                                "updated_at": msg_ts,
                                "payload_json": json.dumps(item_payload, ensure_ascii=False),
                                "inline_work_output": 0,
                            },
                            cache=col_cache,
                        )
                        if has_turn_item_positions:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO orchestration_v2_turn_item_positions (thread_id, turn_item_id, ordinal)
                                VALUES (?, ?, ?)
                                """,
                                (thread_id, item_id, ordinal),
                            )
                        seq = _append_orchestration_event(
                            conn,
                            event_id=f"sessions-bridge:turn-item:{item_id}",
                            thread_id=thread_id,
                            stream_version=stream_ver,
                            event_type="turn-item.updated",
                            occurred_at=msg_ts,
                            actor_kind="server",
                            payload=item_payload,
                            col_cache=col_cache,
                        )
                        if seq:
                            max_event_seq = max(max_event_seq, seq)
                        stream_ver += 1

                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=prep.source_harness,
                            session_id=prep.session_id,
                            target_id=thread_id,
                            title=prep.title,
                            status="overwritten" if exists else "imported",
                            message_count=len(prep.messages),
                            detail=f"project={pid}, provider={driver}/{model_name}{running_note}",
                        )
                    )

                if has_metadata_table and max_event_seq > 0:
                    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                    conn.execute(
                        """
                        UPDATE orchestration_v2_projection_metadata
                        SET last_sequence = MAX(last_sequence, ?), updated_at = ?
                        WHERE projection_name = 'thread-projections'
                        """,
                        (max_event_seq, now_iso),
                    )
        finally:
            conn.close()

        return results

    def delete_sessions(self, sessions: list[Session], options: DeleteOptions) -> list[DeleteResult]:
        db_path = options.target or DEFAULT_T3_DB
        if db_path.is_dir():
            db_path = db_path / "statev2.sqlite"
        if not db_path.exists():
            return [
                DeleteResult(
                    harness=self.name,
                    session_id=s.session_id,
                    title=s.title,
                    status="not_found",
                    detail=f"Database not found: {db_path}",
                )
                for s in sessions
            ]

        running_note = ""
        if db_path.resolve() == DEFAULT_T3_DB.resolve() and is_app_process_running(("T3 Code", "t3-code")):
            running_note = " (note: T3 Code appears to be running)"

        results: list[DeleteResult] = []
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(str(db_path), timeout=30.0)
            conn.execute("PRAGMA busy_timeout = 10000")
            has_threads = _has_table(conn, "orchestration_v2_projection_threads")
            has_events = _has_table(conn, "orchestration_events")

            existing_ids: set[str] = set()
            for s in sessions:
                tid = s.session_id
                found = False
                if has_threads:
                    found = bool(
                        conn.execute(
                            "SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                            (tid,),
                        ).fetchone()
                    )
                if not found and has_events:
                    found = bool(
                        conn.execute(
                            "SELECT 1 FROM orchestration_events WHERE aggregate_kind = 'thread' AND stream_id = ? LIMIT 1",
                            (tid,),
                        ).fetchone()
                    )
                if found:
                    existing_ids.add(tid)

            if options.dry_run:
                for s in sessions:
                    if s.session_id in existing_ids:
                        results.append(
                            DeleteResult(
                                harness=self.name,
                                session_id=s.session_id,
                                title=s.title,
                                status="dry_run",
                                detail=f"{db_path} (thread_id={s.session_id}){running_note}",
                            )
                        )
                    else:
                        results.append(
                            DeleteResult(
                                harness=self.name,
                                session_id=s.session_id,
                                title=s.title,
                                status="not_found",
                                detail=str(db_path),
                            )
                        )
                return results

            if existing_ids and options.backup:
                backup_sqlite_db(db_path)

            with conn:
                for s in sessions:
                    if s.session_id not in existing_ids:
                        results.append(
                            DeleteResult(
                                harness=self.name,
                                session_id=s.session_id,
                                title=s.title,
                                status="not_found",
                                detail=str(db_path),
                            )
                        )
                        continue
                    _delete_existing_thread(conn, s.session_id)
                    results.append(
                        DeleteResult(
                            harness=self.name,
                            session_id=s.session_id,
                            title=s.title,
                            status="deleted",
                            detail=f"{db_path}{running_note}",
                        )
                    )
        except Exception as exc:
            err_msg = f"Failed to clean {db_path.name}: {exc}"
            results = [
                DeleteResult(
                    harness=self.name,
                    session_id=s.session_id,
                    title=s.title,
                    status="error",
                    detail=str(db_path),
                    error=err_msg,
                )
                for s in sessions
            ]
        finally:
            if conn is not None:
                conn.close()

        return results
