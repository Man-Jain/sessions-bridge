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
    prepare_sessions_for_target,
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
    HarnessAdapter,
    HarnessStatus,
    ImportOptions,
    ImportResult,
    LoadOptions,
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


def _resolve_project_id(
    conn: sqlite3.Connection,
    cwd: str,
    explicit_project_id: Optional[str] = None,
) -> str:
    if explicit_project_id:
        row = conn.execute(
            "SELECT project_id FROM projection_projects WHERE project_id = ? AND deleted_at IS NULL",
            (explicit_project_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"T3 project_id not found: {explicit_project_id}")
        return row[0]

    projects = conn.execute(
        "SELECT project_id, title, workspace_root FROM projection_projects WHERE deleted_at IS NULL"
    ).fetchall()

    if cwd:
        norm_cwd = os.path.normpath(cwd)
        matches: list[tuple[int, str]] = []
        for pid, _title, root in projects:
            if not root:
                continue
            norm_root = os.path.normpath(root)
            if norm_cwd == norm_root or norm_cwd.startswith(norm_root.rstrip("/") + "/"):
                matches.append((len(norm_root), pid))
        if matches:
            matches.sort(reverse=True)
            return matches[0][1]

    for pid, title, root in projects:
        if title == "No project" or (root and root.endswith("/.t3/scratch")):
            return pid

    if projects:
        return projects[0][0]

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    fallback_id = "import-default-project"
    fallback_root = str(Path.home() / ".t3" / "scratch")
    conn.execute(
        """
        INSERT INTO projection_projects (
            project_id, title, workspace_root, scripts_json, created_at, updated_at
        ) VALUES (?, ?, ?, '[]', ?, ?)
        """,
        (fallback_id, "No project", fallback_root, now_iso, now_iso),
    )
    return fallback_id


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
) -> Optional[int]:
    if not _has_table(conn, "orchestration_events"):
        return None
    meta = {"providerInstanceId": provider_instance_id} if provider_instance_id else {}
    cur = conn.execute(
        """
        INSERT OR REPLACE INTO orchestration_events (
            event_id, aggregate_kind, stream_id, stream_version, event_type,
            occurred_at, command_id, causation_event_id, correlation_id,
            actor_kind, payload_json, metadata_json, application_event_version
        ) VALUES (?, 'thread', ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, 2)
        """,
        (
            event_id,
            thread_id,
            stream_version,
            event_type,
            occurred_at,
            actor_kind,
            json.dumps(payload, ensure_ascii=False),
            json.dumps(meta, ensure_ascii=False),
        ),
    )
    return cur.lastrowid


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
                rt_row = conn.execute(
                    "SELECT runtime_payload_json FROM provider_session_runtime WHERE thread_id = ?",
                    (tid,),
                ).fetchone()
                if rt_row and rt_row[0]:
                    try:
                        rt_payload = json.loads(rt_row[0])
                        if rt_payload.get("cwd"):
                            cwd = str(rt_payload["cwd"])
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
                    pid = _resolve_project_id(conn, prep.cwd, options.project_id)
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
                has_metadata_table = _has_table(conn, "orchestration_v2_projection_metadata")
                has_events_table = _has_table(conn, "orchestration_events")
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
                    pid = _resolve_project_id(conn, prep.cwd, options.project_id)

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
                    worktree_path = prep.cwd if (prep.cwd and os.path.isdir(prep.cwd)) else None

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

                    conn.execute(
                        """
                        INSERT INTO orchestration_v2_projection_threads (
                            thread_id, project_id, title, default_provider, runtime_mode,
                            interaction_mode, active_provider_thread_id, created_at, updated_at,
                            archived_at, deleted_at, payload_json, provider_instance_id, fork_run_ids_json
                        ) VALUES (?, ?, ?, ?, 'full-access', 'default', NULL, ?, ?, NULL, NULL, ?, ?, NULL)
                        """,
                        (
                            thread_id,
                            pid,
                            prep.title,
                            driver,
                            created_at,
                            updated_at,
                            json.dumps(thread_payload, ensure_ascii=False),
                            provider_inst,
                        ),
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
                        conn.execute(
                            """
                            INSERT INTO orchestration_v2_projection_turn_items (
                                turn_item_id, thread_id, run_id, node_id, provider_thread_id,
                                provider_turn_id, parent_item_id, ordinal, type, status,
                                updated_at, payload_json, inline_work_output
                            ) VALUES (?, ?, NULL, NULL, NULL, NULL, NULL, ?, 'system_notice', 'completed', ?, ?, 0)
                            """,
                            (notice_id, thread_id, ordinal, created_at, json.dumps(notice_payload, ensure_ascii=False)),
                        )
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
                        conn.execute(
                            """
                            INSERT INTO orchestration_v2_projection_messages (
                                message_id, thread_id, run_id, node_id, role, streaming,
                                created_at, updated_at, payload_json, search_text, cjk_bigrams
                            ) VALUES (?, ?, NULL, NULL, ?, 0, ?, ?, ?, NULL, NULL)
                            """,
                            (msg_id, thread_id, msg.role, msg_ts, msg_ts, json.dumps(msg_payload, ensure_ascii=False)),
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

                        conn.execute(
                            """
                            INSERT INTO orchestration_v2_projection_turn_items (
                                turn_item_id, thread_id, run_id, node_id, provider_thread_id,
                                provider_turn_id, parent_item_id, ordinal, type, status,
                                updated_at, payload_json, inline_work_output
                            ) VALUES (?, ?, NULL, NULL, NULL, NULL, NULL, ?, ?, 'completed', ?, ?, 0)
                            """,
                            (item_id, thread_id, ordinal, item_type, msg_ts, json.dumps(item_payload, ensure_ascii=False)),
                        )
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
