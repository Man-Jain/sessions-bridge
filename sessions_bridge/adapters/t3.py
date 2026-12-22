from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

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
    trim_messages,
)


DEFAULT_T3_DB = Path.home() / ".t3" / "userdata" / "statev2.sqlite"
UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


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
        "orchestration_v2_projection_provider_threads",
        "orchestration_v2_projection_threads",
        "provider_session_runtime",
    ]
    for tbl in tables_with_thread_id:
        conn.execute(f'DELETE FROM "{tbl}" WHERE thread_id = ?', (thread_id,))


def _format_message_text(msg: ChatMessage) -> str:
    parts: list[str] = []
    if msg.tools:
        for t in msg.tools:
            snippet = t.content if len(t.content) <= 1000 else t.content[:1000] + "\n... [truncated]"
            parts.append(f"[{t.kind} {t.name}]\n{snippet}")
    if msg.text:
        parts.append(msg.text)
    return "\n\n".join(parts).strip()


def _resolve_t3_provider(session: Session, explicit_provider: Optional[str]) -> tuple[str, Optional[str]]:
    if explicit_provider:
        return explicit_provider, explicit_provider
    if session.source_harness == "antigravity":
        return "antigravity", "antigravity"
    if session.source_harness == "claude":
        return "claudeAgent", "claudeAgent"
    return "codex", "codex"


def _make_t3_thread_id(session: Session) -> str:
    if session.source_harness == "t3":
        return session.session_id
    return f"import:{session.source_harness}:{session.session_id}"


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
                        if options.keep_boilerplate or role != "user"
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

        if options.dry_run:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
            try:
                results: list[ImportResult] = []
                for s in sessions:
                    thread_id = _make_t3_thread_id(s)
                    exists = conn.execute(
                        "SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                        (thread_id,),
                    ).fetchone()
                    pid = _resolve_project_id(conn, s.cwd, options.project_id)
                    kept, _ = trim_messages(s.messages, options.max_messages)
                    status = "skipped_existing" if (exists and not options.overwrite) else "dry_run"
                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=s.source_harness,
                            session_id=s.session_id,
                            target_id=thread_id,
                            title=s.title,
                            status=status,
                            message_count=len(kept),
                            detail=f"project={pid}",
                        )
                    )
                return results
            finally:
                conn.close()

        if options.backup:
            backup_sqlite_db(db_path)

        conn = sqlite3.connect(str(db_path), timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 10000")
        results = []

        try:
            with conn:
                for s in sessions:
                    thread_id = _make_t3_thread_id(s)
                    exists = conn.execute(
                        "SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                        (thread_id,),
                    ).fetchone()
                    pid = _resolve_project_id(conn, s.cwd, options.project_id)
                    kept, dropped = trim_messages(s.messages, options.max_messages)

                    if exists and not options.overwrite:
                        results.append(
                            ImportResult(
                                target_harness=self.name,
                                source_harness=s.source_harness,
                                session_id=s.session_id,
                                target_id=thread_id,
                                title=s.title,
                                status="skipped_existing",
                                message_count=len(kept),
                                detail=f"project={pid}",
                            )
                        )
                        continue

                    if exists and options.overwrite:
                        _delete_existing_thread(conn, thread_id)

                    if not kept:
                        continue

                    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    created_at = normalize_iso_timestamp(s.created_at) or now_iso
                    updated_at = normalize_iso_timestamp(s.updated_at) or created_at
                    driver, provider_inst = _resolve_t3_provider(s, options.t3_provider)
                    model_name = options.model or s.model or (
                        "gemini-4-hydrogen" if driver == "antigravity" else "gpt-5.4"
                    )
                    is_codex_uuid = s.source_harness == "codex" and bool(UUID_RE.match(s.session_id))
                    provider_thread_id = (
                        f"provider-thread:provider:{driver}:provider-instance:{provider_inst}:native-thread:{s.session_id}"
                    )

                    thread_payload = {
                        "createdBy": "system",
                        "creationSource": "server",
                        "id": thread_id,
                        "projectId": pid,
                        "title": s.title,
                        "providerInstanceId": provider_inst,
                        "modelSelection": {"instanceId": provider_inst, "model": model_name},
                        "runtimeMode": "full-access",
                        "interactionMode": "default",
                        "branch": None,
                        "worktreePath": None,
                        "linkedPullRequest": None,
                        "branchPullRequest": None,
                        "activeProviderThreadId": provider_thread_id,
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
                        "settledOverride": "settled",
                        "settledAt": updated_at,
                        "unsettledAt": None,
                        "snoozedUntil": None,
                        "snoozedAt": None,
                        "pinnedAt": None,
                        "pinOrderKey": None,
                        "activeOrderKey": None,
                        "lastVisitedAt": None,
                        "deletedAt": None,
                    }

                    conn.execute(
                        """
                        INSERT INTO orchestration_v2_projection_threads (
                            thread_id, project_id, title, default_provider, runtime_mode,
                            interaction_mode, active_provider_thread_id, created_at, updated_at,
                            archived_at, deleted_at, payload_json, provider_instance_id, fork_run_ids_json
                        ) VALUES (?, ?, ?, ?, 'full-access', 'default', ?, ?, ?, NULL, NULL, ?, ?, NULL)
                        """,
                        (
                            thread_id,
                            pid,
                            s.title,
                            driver,
                            provider_thread_id,
                            created_at,
                            updated_at,
                            json.dumps(thread_payload, ensure_ascii=False),
                            provider_inst,
                        ),
                    )

                    provider_thread_payload = {
                        "id": provider_thread_id,
                        "driver": driver,
                        "providerInstanceId": provider_inst,
                        "providerSessionId": None,
                        "appThreadId": thread_id,
                        "ownerNodeId": None,
                        "nativeThreadRef": (
                            {"driver": "codex", "nativeId": s.session_id, "strength": "strong"}
                            if is_codex_uuid
                            else None
                        ),
                        "nativeConversationHeadRef": None,
                        "status": "idle",
                        "firstRunOrdinal": None,
                        "lastRunOrdinal": None,
                        "handoffIds": [],
                        "forkedFrom": None,
                        "pendingBackgroundTasks": [],
                        "contextUsage": None,
                        "nativeMetadata": None,
                        "goal": None,
                        "createdAt": created_at,
                        "updatedAt": updated_at,
                    }

                    conn.execute(
                        """
                        INSERT INTO orchestration_v2_projection_provider_threads (
                            provider_thread_id, thread_id, owner_node_id, provider,
                            provider_session_id, status, first_run_ordinal, last_run_ordinal,
                            updated_at, payload_json, driver, provider_instance_id
                        ) VALUES (?, ?, NULL, ?, NULL, 'idle', NULL, NULL, ?, ?, ?, ?)
                        """,
                        (
                            provider_thread_id,
                            thread_id,
                            driver,
                            updated_at,
                            json.dumps(provider_thread_payload, ensure_ascii=False),
                            driver,
                            provider_inst,
                        ),
                    )

                    ordinal = 0

                    if dropped > 0:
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
                                f"{dropped} earlier messages were not imported. "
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

                    for idx, msg in enumerate(kept):
                        msg_ts = normalize_iso_timestamp(msg.timestamp) or updated_at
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

                    imported_transcripts = [
                        {
                            "provider": s.source_harness,
                            "providerInstanceId": provider_inst,
                            "providerSessionId": s.session_id,
                            "filePath": sf.file_path,
                            "size": sf.size,
                            "mtimeMs": sf.mtime_ms,
                        }
                        for sf in s.source_files
                    ]
                    runtime_payload = {
                        "cwd": s.cwd or None,
                        "importedTranscripts": imported_transcripts,
                    }
                    resume_cursor = {"threadId": s.session_id} if is_codex_uuid else None
                    conn.execute(
                        """
                        INSERT INTO provider_session_runtime (
                            thread_id, provider_name, adapter_key, runtime_mode, status,
                            last_seen_at, resume_cursor_json, runtime_payload_json, provider_instance_id
                        ) VALUES (?, ?, ?, 'full-access', 'stopped', ?, ?, ?, ?)
                        """,
                        (
                            thread_id,
                            driver,
                            driver,
                            updated_at,
                            json.dumps(resume_cursor) if resume_cursor else None,
                            json.dumps(runtime_payload, ensure_ascii=False),
                            provider_inst,
                        ),
                    )

                    results.append(
                        ImportResult(
                            target_harness=self.name,
                            source_harness=s.source_harness,
                            session_id=s.session_id,
                            target_id=thread_id,
                            title=s.title,
                            status="overwritten" if exists else "imported",
                            message_count=len(kept),
                            detail=f"project={pid}",
                        )
                    )
        finally:
            conn.close()

        return results
