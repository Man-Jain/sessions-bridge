from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Optional

from ..import_pipeline import (
    atomic_write_text,
    backup_file,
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

try:
    from compression import zstd as _stdlib_zstd  # Python 3.14+
except ImportError:
    _stdlib_zstd = None

try:
    import zstandard as _zstandard
except ImportError:
    _zstandard = None


DEFAULT_CODEX_DIR = Path.home() / ".codex"
DEFAULT_CODEX_SESSIONS_DIR = DEFAULT_CODEX_DIR / "sessions"


def iter_codex_lines(path: Path) -> Iterator[str]:
    """Stream lines from a .jsonl or .jsonl.zst session file."""
    if path.suffix == ".zst":
        if _stdlib_zstd is not None:
            with _stdlib_zstd.open(path, mode="rt", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    yield line
            return
        if _zstandard is not None:
            dctx = _zstandard.ZstdDecompressor()
            with open(path, "rb") as raw_fh, dctx.stream_reader(raw_fh) as reader:
                text_stream = io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
                for line in text_stream:
                    yield line
            return
        proc = subprocess.Popen(
            ["zstd", "-dc", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                yield line
        finally:
            proc.stdout.close()
            rc = proc.wait()
            if rc != 0:
                err = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(f"zstd failed on {path} (exit {rc}): {err.strip()}")
    else:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                yield line


def _extract_content_blocks(content: object) -> tuple[str, list[str]]:
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return "", []
    parts: list[str] = []
    images: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype in ("input_text", "output_text", "text"):
            txt = block.get("text")
            if isinstance(txt, str) and txt:
                parts.append(txt)
        elif btype == "input_image":
            url = block.get("image_url") or ""
            label = "[image: inline data]" if url.startswith("data:") else f"[image: {url}]"
            images.append(label)
            parts.append(label)
    return "\n".join(parts).strip(), images


def _format_tool_output(output: object) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        chunks = []
        for item in output:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    chunks.append(txt)
            elif isinstance(item, str):
                chunks.append(item)
        return "\n".join(chunks)
    return json.dumps(output, ensure_ascii=False)


def _guess_session_id_from_filename(path: Path) -> str:
    name = path.name
    for suffix in (".jsonl.zst", ".jsonl"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    m = re.search(
        r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:_[0-9a-f-]+)?$",
        name,
        re.IGNORECASE,
    )
    if m:
        return m.group(1)
    return name


def discover_codex_files(sessions_dir: Path) -> list[Path]:
    if sessions_dir.is_file():
        return [sessions_dir]
    if not sessions_dir.exists():
        return []
    files: list[Path] = []
    for root, _, filenames in os.walk(sessions_dir):
        for fn in filenames:
            if fn.endswith(".jsonl") or fn.endswith(".jsonl.zst"):
                files.append(Path(root) / fn)
    files.sort()
    return files


def _load_codex_titles(codex_dir: Path) -> dict[str, dict]:
    meta: dict[str, dict] = {}
    idx_path = codex_dir / "session_index.jsonl"
    if idx_path.exists():
        try:
            for line in idx_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line)
                sid = obj.get("id")
                if sid:
                    meta[sid] = {
                        "title": obj.get("thread_name") or "",
                        "updated_at": obj.get("updated_at") or "",
                    }
        except Exception:
            pass

    state_db = codex_dir / "state_5.sqlite"
    if state_db.exists():
        try:
            conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=5.0)
            for sid, title, cwd, model in conn.execute(
                "SELECT id, title, cwd, model FROM threads"
            ):
                entry = meta.setdefault(sid, {})
                if title and not entry.get("title"):
                    entry["title"] = title
                if cwd:
                    entry["cwd"] = cwd
                if model:
                    entry["model"] = model
            conn.close()
        except Exception:
            pass

    global_state = codex_dir / ".codex-global-state.json"
    if global_state.exists():
        try:
            gdata = json.loads(global_state.read_text(encoding="utf-8", errors="replace"))
            if isinstance(gdata, dict):
                local_projects = gdata.get("local-projects") or {}
                assignments = gdata.get("thread-project-assignments") or {}
                if isinstance(local_projects, dict) and isinstance(assignments, dict):
                    for sid, assign in assignments.items():
                        if not isinstance(assign, dict):
                            continue
                        pid = str(assign.get("projectId") or "")
                        proj = local_projects.get(pid)
                        if not isinstance(proj, dict):
                            continue
                        roots = proj.get("rootPaths")
                        if isinstance(roots, list) and roots and isinstance(roots[0], str) and roots[0]:
                            entry = meta.setdefault(sid, {})
                            entry["project_cwd"] = roots[0]
                            if not entry.get("cwd"):
                                entry["cwd"] = roots[0]
        except Exception:
            pass
    return meta


def parse_codex_files(
    files: Iterable[Path],
    *,
    include_developer: bool = False,
    keep_boilerplate: bool = False,
    include_tools: bool = False,
    include_reasoning: bool = False,
    include_compacted: bool = False,
    index_meta: Optional[dict[str, dict]] = None,
) -> list[Session]:
    """Parse and merge Codex rollout files grouped by session_id."""
    grouped: dict[str, list[Path]] = {}
    for path in files:
        sid = None
        try:
            for line in iter_codex_lines(path):
                if not line.strip():
                    continue
                obj = json.loads(line)
                if obj.get("type") == "session_meta":
                    payload = obj.get("payload") or {}
                    if isinstance(payload, dict):
                        sid = payload.get("session_id") or payload.get("id")
                    break
        except Exception:
            pass
        if not sid:
            sid = _guess_session_id_from_filename(path)
        grouped.setdefault(sid, []).append(path)

    sessions: list[Session] = []
    index_meta = index_meta or {}

    for sid, session_files in grouped.items():
        session_files.sort()
        created_at = ""
        updated_at = ""
        cwd = ""
        model: Optional[str] = None
        model_provider: Optional[str] = None
        originator: Optional[str] = None
        cli_version: Optional[str] = None
        source_infos: list[SourceFileInfo] = []
        messages: list[ChatMessage] = []
        notices: list[str] = []
        pending_tools: list[ToolEvent] = []
        pending_reasoning: list[str] = []
        seen_keys: set[tuple[str, str, str]] = set()
        call_names: dict[str, str] = {}

        for fpath in session_files:
            st = fpath.stat()
            source_infos.append(
                SourceFileInfo(
                    file_path=str(fpath),
                    size=st.st_size,
                    mtime_ms=int(st.st_mtime * 1000),
                )
            )
            for line in iter_codex_lines(fpath):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ts = normalize_iso_timestamp(obj.get("timestamp") or "")
                if ts:
                    if not created_at or ts < created_at:
                        created_at = ts
                    if not updated_at or ts > updated_at:
                        updated_at = ts

                rtype = obj.get("type")
                payload = obj.get("payload")

                if rtype == "session_meta" and isinstance(payload, dict):
                    cwd = cwd or str(payload.get("cwd") or "")
                    model_provider = model_provider or payload.get("model_provider")
                    originator = originator or payload.get("originator")
                    cli_version = cli_version or payload.get("cli_version")
                    pt = normalize_iso_timestamp(payload.get("timestamp") or "")
                    if pt and (not created_at or pt < created_at):
                        created_at = pt

                elif rtype == "turn_context" and isinstance(payload, dict):
                    if payload.get("model"):
                        model = str(payload["model"])
                    if not cwd and payload.get("cwd"):
                        cwd = str(payload["cwd"])

                elif rtype == "event_msg" and isinstance(payload, dict):
                    pt = payload.get("type")
                    if pt == "thread_settings_applied":
                        ts_settings = payload.get("thread_settings") or {}
                        if isinstance(ts_settings, dict) and ts_settings.get("model"):
                            model = str(ts_settings["model"])

                elif rtype == "compacted" and include_compacted:
                    notices.append(f"Context compacted at {ts}")
                    messages.append(
                        ChatMessage(
                            role="system",
                            text="[Context compacted]",
                            raw_text="[Context compacted]",
                            timestamp=ts,
                        )
                    )

                elif rtype == "response_item" and isinstance(payload, dict):
                    pt = payload.get("type")
                    if pt == "message":
                        role = str(payload.get("role") or "assistant")
                        if role == "developer" and not include_developer:
                            continue
                        raw_text, images = _extract_content_blocks(payload.get("content"))
                        text = (
                            raw_text
                            if keep_boilerplate
                            else strip_harness_boilerplate(raw_text, "codex")
                        )
                        if not text and not images:
                            if not include_tools or not pending_tools:
                                continue

                        dedup_key = (ts, role, raw_text[:200])
                        if dedup_key in seen_keys:
                            continue
                        seen_keys.add(dedup_key)

                        msg = ChatMessage(
                            role=role,
                            text=text,
                            raw_text=raw_text,
                            timestamp=ts,
                            phase=payload.get("phase"),
                            model=model,
                            tools=pending_tools if role == "assistant" and include_tools else [],
                            reasoning=pending_reasoning if role == "assistant" and include_reasoning else [],
                            images=images,
                        )
                        if role == "assistant":
                            pending_tools = []
                            pending_reasoning = []
                        messages.append(msg)

                    elif pt in ("custom_tool_call", "function_call") and include_tools:
                        name = str(payload.get("name") or "tool")
                        call_id = str(payload.get("call_id") or "")
                        if call_id:
                            call_names[call_id] = name
                        raw_input = payload.get("input")
                        if raw_input is None:
                            raw_input = payload.get("arguments")
                        content = raw_input if isinstance(raw_input, str) else json.dumps(raw_input, ensure_ascii=False)
                        pending_tools.append(
                            ToolEvent(kind="call", name=name, call_id=call_id, content=content or "", timestamp=ts)
                        )

                    elif pt in ("custom_tool_call_output", "function_call_output") and include_tools:
                        call_id = str(payload.get("call_id") or "")
                        name = call_names.get(call_id, "tool")
                        out_text = _format_tool_output(payload.get("output"))
                        pending_tools.append(
                            ToolEvent(kind="output", name=name, call_id=call_id, content=out_text, timestamp=ts)
                        )

                    elif pt == "reasoning" and include_reasoning:
                        summary = payload.get("summary")
                        if isinstance(summary, list):
                            texts = [
                                s.get("text", "")
                                for s in summary
                                if isinstance(s, dict) and s.get("text")
                            ]
                            if texts:
                                pending_reasoning.extend(texts)

        if include_tools and pending_tools:
            messages.append(
                ChatMessage(
                    role="assistant",
                    text="(tool activity without final assistant text)",
                    timestamp=updated_at or created_at,
                    model=model,
                    tools=pending_tools,
                    reasoning=pending_reasoning if include_reasoning else [],
                )
            )

        if not messages:
            continue

        messages.sort(key=lambda m: m.timestamp or "")
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        created_at = created_at or now_iso
        updated_at = updated_at or created_at

        idx_entry = index_meta.get(sid) or {}
        if idx_entry.get("project_cwd") and (
            not cwd
            or is_non_project_cwd(cwd)
            or "/.codex/worktrees/" in cwd
            or "/.t3/worktrees/" in cwd
        ):
            if not is_non_project_cwd(idx_entry["project_cwd"]):
                cwd = idx_entry["project_cwd"]
        if not cwd and idx_entry.get("cwd"):
            cwd = idx_entry["cwd"]
        if not model and idx_entry.get("model"):
            model = idx_entry["model"]
        derived = derive_title(messages, f"Codex session {sid[:8]}")
        title = (idx_entry.get("title") or "").strip() or derived

        sessions.append(
            Session(
                session_id=sid,
                source_harness="codex",
                title=title,
                created_at=created_at,
                updated_at=updated_at,
                cwd=cwd,
                model=model,
                model_provider=model_provider,
                originator=originator,
                cli_version=cli_version,
                source_files=source_infos,
                messages=messages,
                notices=notices,
            )
        )

    sessions.sort(key=lambda s: s.updated_at, reverse=True)
    return sessions


def _iso_to_epoch(ts: str) -> int:
    try:
        s = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
        return int(datetime.fromisoformat(s).timestamp())
    except Exception:
        return int(datetime.now(timezone.utc).timestamp())


def _update_codex_global_state(
    codex_home: Path,
    assignments: list[tuple[str, str, int]],
    *,
    backup: bool = True,
) -> None:
    if not assignments:
        return
    global_state_path = codex_home / ".codex-global-state.json"
    state: dict = {}
    if global_state_path.exists():
        try:
            loaded = json.loads(global_state_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}

    local_projects = state.get("local-projects")
    if not isinstance(local_projects, dict):
        local_projects = {}
        state["local-projects"] = local_projects
    project_order = state.get("project-order")
    if not isinstance(project_order, list):
        project_order = []
        state["project-order"] = project_order
    thread_assignments = state.get("thread-project-assignments")
    if not isinstance(thread_assignments, dict):
        thread_assignments = {}
        state["thread-project-assignments"] = thread_assignments
    projectless = state.get("projectless-thread-ids")
    if not isinstance(projectless, list):
        projectless = []
        state["projectless-thread-ids"] = projectless

    changed = False
    for target_sid, cwd, ts_ms in assignments:
        if not cwd or is_non_project_cwd(cwd):
            continue
        candidate_root = resolve_project_workspace_root(cwd)
        if not candidate_root or is_non_project_cwd(candidate_root):
            continue

        matched_pid: Optional[str] = None
        best_len = -1
        for pid, pinfo in local_projects.items():
            if not isinstance(pinfo, dict):
                continue
            roots = pinfo.get("rootPaths")
            if not isinstance(roots, list):
                continue
            for rp in roots:
                if not isinstance(rp, str) or not rp or is_non_project_cwd(rp):
                    continue
                if is_path_within_workspace(cwd, rp) or is_path_within_workspace(candidate_root, rp):
                    rlen = len(os.path.normpath(rp))
                    if rlen > best_len:
                        best_len = rlen
                        matched_pid = str(pid)

        if matched_pid is None:
            if not os.path.isdir(candidate_root):
                continue
            matched_pid = deterministic_uuid("codex-project", candidate_root)
            local_projects[matched_pid] = {
                "id": matched_pid,
                "name": Path(candidate_root).name or candidate_root,
                "rootPaths": [candidate_root],
                "createdAt": ts_ms,
                "updatedAt": ts_ms,
            }
            if matched_pid not in project_order:
                project_order.append(matched_pid)
            changed = True
        else:
            if matched_pid not in project_order:
                project_order.append(matched_pid)
                changed = True

        desired_assign = {"projectKind": "local", "projectId": matched_pid}
        if thread_assignments.get(target_sid) != desired_assign:
            thread_assignments[target_sid] = desired_assign
            changed = True
        if target_sid in projectless:
            state["projectless-thread-ids"] = [t for t in projectless if t != target_sid]
            projectless = state["projectless-thread-ids"]
            changed = True

    if changed:
        if backup and global_state_path.exists():
            backup_file(global_state_path)
        atomic_write_text(global_state_path, json.dumps(state, indent=2, ensure_ascii=False) + "\n")


class CodexAdapter(HarnessAdapter):
    name = "codex"
    aliases = ("openai-codex",)
    display_name = "Codex (~/.codex)"
    can_read = True
    can_write = True

    def detect(self) -> HarnessStatus:
        codex_dir = DEFAULT_CODEX_DIR
        sessions_dir = DEFAULT_CODEX_SESSIONS_DIR
        binary = find_binary("codex")
        files = discover_codex_files(sessions_dir)
        installed = codex_dir.exists() or binary is not None
        locs = [str(p) for p in (codex_dir, sessions_dir) if p.exists()]
        return HarnessStatus(
            name=self.name,
            display_name=self.display_name,
            installed=installed,
            can_read=True,
            can_write=True,
            session_count=len({_guess_session_id_from_filename(f) for f in files}) if files else 0,
            locations=locs,
            binary=binary,
        )

    def load_sessions(self, options: LoadOptions) -> list[Session]:
        source = options.source or DEFAULT_CODEX_SESSIONS_DIR
        files = discover_codex_files(source)
        if not files:
            return []

        if options.session_ids:
            wanted = options.session_ids
            matched = [f for f in files if _guess_session_id_from_filename(f) in wanted or any(sid in f.name for sid in wanted)]
            if matched:
                files = matched

        if options.session_filter:
            sf = options.session_filter
            matched = [f for f in files if sf in f.name]
            if matched:
                files = matched

        if (
            options.limit
            and options.limit > 0
            and not options.cwd_filter
            and not options.since_filter
            and not options.session_filter
            and not options.session_ids
        ):
            by_sid: dict[str, list[Path]] = {}
            for f in files:
                by_sid.setdefault(_guess_session_id_from_filename(f), []).append(f)
            ordered_groups = sorted(
                by_sid.values(),
                key=lambda grp: max(p.stat().st_mtime for p in grp),
                reverse=True,
            )
            files = [p for grp in ordered_groups[: options.limit * 2] for p in grp]

        codex_dir = source.parent if source.name == "sessions" else DEFAULT_CODEX_DIR
        index_meta = _load_codex_titles(codex_dir) if codex_dir.exists() else {}
        sessions = parse_codex_files(
            files,
            include_developer=options.include_developer,
            keep_boilerplate=options.keep_boilerplate,
            include_tools=options.include_tools,
            include_reasoning=options.include_reasoning,
            include_compacted=options.include_compacted,
            index_meta=index_meta,
        )
        return filter_sessions(sessions, options)

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        codex_home = options.target or DEFAULT_CODEX_DIR
        sessions_root = codex_home / "sessions"
        index_path = codex_home / "session_index.jsonl"
        state_db = codex_home / "state_5.sqlite"

        existing_files = discover_codex_files(sessions_root) if sessions_root.exists() else []
        existing_by_sid: dict[str, list[Path]] = {}
        for f in existing_files:
            existing_by_sid.setdefault(_guess_session_id_from_filename(f), []).append(f)

        prepared = prepare_sessions_for_target(sessions, self.name, options)
        results: list[ImportResult] = []
        index_entries_to_append: list[dict] = []
        db_rows_to_upsert: list[dict] = []
        global_state_assignments: list[tuple[str, str, int]] = []

        for prep in prepared:
            target_sid = prep.target_id
            kept = prep.messages
            created_at = prep.created_at
            updated_at = prep.updated_at
            dt_prefix = created_at[:10]
            y, m, d = (dt_prefix.split("-") + ["01", "01", "01"])[:3]
            ts_slug = created_at[:19].replace(":", "-")
            rollout_path = sessions_root / y / m / d / f"rollout-{ts_slug}-{target_sid}.jsonl"

            existing = existing_by_sid.get(target_sid, [])
            if existing and not options.overwrite:
                results.append(
                    ImportResult(
                        target_harness=self.name,
                        source_harness=prep.source_harness,
                        session_id=prep.session_id,
                        target_id=target_sid,
                        title=prep.title,
                        status="skipped_existing",
                        message_count=len(kept),
                        detail=str(existing[0]),
                    )
                )
                continue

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
                        detail=str(rollout_path),
                    )
                )
                continue

            if existing and options.overwrite:
                for old_p in existing:
                    if old_p.exists():
                        old_p.unlink()

            rollout_path.parent.mkdir(parents=True, exist_ok=True)
            model_name = prep.target_model
            cwd = prep.cwd
            records: list[dict] = []
            next_ordinal = 0

            def add_rec(rec_ts: str, rec_type: str, payload: dict) -> None:
                nonlocal next_ordinal
                records.append(
                    {
                        "timestamp": rec_ts,
                        "ordinal": next_ordinal,
                        "type": rec_type,
                        "payload": payload,
                    }
                )
                next_ordinal += 1

            add_rec(
                created_at,
                "session_meta",
                {
                    "id": target_sid,
                    "session_id": target_sid,
                    "timestamp": created_at,
                    "cwd": cwd,
                    "originator": "sessions_bridge",
                    "cli_version": "0.179.0",
                    "source": "vscode",
                    "thread_source": "user",
                    "model_provider": "openai",
                    "imported_from": prep.source_harness,
                },
            )

            first_user = ""
            turn_idx = 0
            current_turn_id: Optional[str] = None
            last_agent_text: Optional[str] = None

            def start_turn(turn_ts: str) -> None:
                nonlocal turn_idx, current_turn_id, last_agent_text
                if current_turn_id is not None:
                    add_rec(
                        turn_ts,
                        "event_msg",
                        {
                            "type": "task_complete",
                            "turn_id": current_turn_id,
                            "last_agent_message": last_agent_text,
                        },
                    )
                turn_idx += 1
                current_turn_id = str(uuid.uuid5(uuid.UUID(target_sid), f"codex-turn:{turn_idx}"))
                last_agent_text = None
                add_rec(
                    turn_ts,
                    "event_msg",
                    {
                        "type": "task_started",
                        "turn_id": current_turn_id,
                        "root_turn_id": current_turn_id,
                    },
                )
                add_rec(
                    turn_ts,
                    "turn_context",
                    {
                        "turn_id": current_turn_id,
                        "root_turn_id": current_turn_id,
                        "cwd": cwd,
                        "model": model_name,
                    },
                )

            for msg in kept:
                msg_ts = msg.timestamp or updated_at
                if msg.role == "user" or current_turn_id is None:
                    start_turn(msg_ts)

                if msg.role == "user":
                    if not first_user:
                        first_user = msg.text
                    if msg.text:
                        add_rec(
                            msg_ts,
                            "event_msg",
                            {"type": "user_message", "message": msg.text},
                        )
                    add_rec(
                        msg_ts,
                        "response_item",
                        {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": msg.text}],
                        },
                    )
                    continue

                if msg.tools:
                    for t in msg.tools:
                        tool_ts = normalize_iso_timestamp(t.timestamp) or msg_ts
                        if t.kind == "call":
                            add_rec(
                                tool_ts,
                                "response_item",
                                {
                                    "type": "function_call",
                                    "name": t.name,
                                    "call_id": t.call_id or f"call_{next_ordinal}",
                                    "arguments": t.content,
                                },
                            )
                        else:
                            add_rec(
                                tool_ts,
                                "response_item",
                                {
                                    "type": "function_call_output",
                                    "call_id": t.call_id or f"call_{next_ordinal}",
                                    "output": [{"type": "input_text", "text": t.content}],
                                },
                            )

                block_type = "output_text" if msg.role == "assistant" else "input_text"
                add_rec(
                    msg_ts,
                    "response_item",
                    {
                        "type": "message",
                        "role": msg.role,
                        "content": [{"type": block_type, "text": msg.text}],
                    },
                )
                if msg.role == "assistant" and msg.text:
                    add_rec(
                        msg_ts,
                        "event_msg",
                        {"type": "agent_message", "message": msg.text},
                    )
                    last_agent_text = msg.text

            if current_turn_id is not None:
                add_rec(
                    updated_at,
                    "event_msg",
                    {
                        "type": "task_complete",
                        "turn_id": current_turn_id,
                        "last_agent_message": last_agent_text,
                    },
                )

            atomic_write_text(
                rollout_path,
                "\n".join(json.dumps(rec, ensure_ascii=False) for rec in records) + "\n",
            )

            index_entries_to_append.append(
                {
                    "id": target_sid,
                    "thread_name": prep.title,
                    "updated_at": updated_at,
                }
            )
            db_rows_to_upsert.append(
                {
                    "id": target_sid,
                    "rollout_path": str(rollout_path),
                    "created_at": _iso_to_epoch(created_at),
                    "updated_at": _iso_to_epoch(updated_at),
                    "cwd": cwd,
                    "title": prep.title,
                    "model": model_name,
                    "first_user_message": first_user[:4000],
                }
            )
            global_state_assignments.append(
                (target_sid, cwd, _iso_to_epoch(updated_at) * 1000)
            )

            results.append(
                ImportResult(
                    target_harness=self.name,
                    source_harness=prep.source_harness,
                    session_id=prep.session_id,
                    target_id=target_sid,
                    title=prep.title,
                    status="overwritten" if existing else "imported",
                    message_count=len(kept),
                    detail=str(rollout_path),
                )
            )

        if index_entries_to_append and (codex_home.exists() or options.target is not None):
            codex_home.mkdir(parents=True, exist_ok=True)
            with open(index_path, "a", encoding="utf-8") as fh:
                for item in index_entries_to_append:
                    fh.write(json.dumps(item, ensure_ascii=False) + "\n")

        if db_rows_to_upsert and state_db.exists():
            if options.backup:
                from .t3 import backup_sqlite_db
                backup_sqlite_db(state_db)
            conn = sqlite3.connect(str(state_db), timeout=30.0)
            conn.execute("PRAGMA busy_timeout = 10000")
            try:
                with conn:
                    for r in db_rows_to_upsert:
                        conn.execute(
                            """
                            INSERT INTO threads (
                                id, rollout_path, created_at, updated_at, source, model_provider,
                                cwd, title, sandbox_policy, approval_mode, tokens_used, has_user_event,
                                archived, cli_version, first_user_message, model, created_at_ms, updated_at_ms,
                                preview, recency_at, recency_at_ms, originator
                            ) VALUES (?, ?, ?, ?, 'vscode', 'openai', ?, ?, '{"type":"disabled"}', 'never', 0, 1, 0, '0.179.0', ?, ?, ?, ?, ?, ?, ?, 'sessions_bridge')
                            ON CONFLICT(id) DO UPDATE SET
                                rollout_path = excluded.rollout_path,
                                updated_at = excluded.updated_at,
                                source = excluded.source,
                                model_provider = excluded.model_provider,
                                cwd = excluded.cwd,
                                title = excluded.title,
                                cli_version = excluded.cli_version,
                                first_user_message = excluded.first_user_message,
                                model = excluded.model,
                                updated_at_ms = excluded.updated_at_ms,
                                preview = excluded.preview,
                                recency_at = excluded.recency_at,
                                recency_at_ms = excluded.recency_at_ms
                            """,
                            (
                                r["id"],
                                r["rollout_path"],
                                r["created_at"],
                                r["updated_at"],
                                r["cwd"],
                                r["title"],
                                r["first_user_message"],
                                r["model"],
                                r["created_at"] * 1000,
                                r["updated_at"] * 1000,
                                r["first_user_message"][:200],
                                r["updated_at"],
                                r["updated_at"] * 1000,
                            ),
                        )
            finally:
                conn.close()

        if global_state_assignments:
            _update_codex_global_state(
                codex_home,
                global_state_assignments,
                backup=options.backup,
            )

        return results

    def delete_sessions(self, sessions: list[Session], options: DeleteOptions) -> list[DeleteResult]:
        if options.target is not None:
            t = options.target
            if t.is_file():
                resolved_sessions: Optional[Path] = None
                for parent in t.parents:
                    if parent.name == "sessions":
                        resolved_sessions = parent
                        break
                if resolved_sessions is not None:
                    codex_home = resolved_sessions.parent
                    sessions_dir = resolved_sessions
                else:
                    codex_home = t.parent
                    sessions_dir = t.parent
            elif t.name == "sessions" and (
                (t.parent / "session_index.jsonl").exists() or (t.parent / "state_5.sqlite").exists()
            ):
                codex_home = t.parent
                sessions_dir = t
            elif (t / "sessions").exists():
                codex_home = t
                sessions_dir = t / "sessions"
            else:
                codex_home = t
                sessions_dir = t
        else:
            codex_home = DEFAULT_CODEX_DIR
            sessions_dir = DEFAULT_CODEX_SESSIONS_DIR

        files_by_sid: dict[str, list[Path]] = {}
        for f in discover_codex_files(sessions_dir):
            files_by_sid.setdefault(_guess_session_id_from_filename(f), []).append(f)

        index_path = codex_home / "session_index.jsonl"
        state_db = codex_home / "state_5.sqlite"
        global_state_path = codex_home / ".codex-global-state.json"

        db_existing: set[str] = set()
        if state_db.exists():
            try:
                conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=10.0)
                try:
                    for s in sessions:
                        if conn.execute("SELECT 1 FROM threads WHERE id = ?", (s.session_id,)).fetchone():
                            db_existing.add(s.session_id)
                finally:
                    conn.close()
            except Exception:
                pass

        results: list[DeleteResult] = []
        results_by_sid: dict[str, list[DeleteResult]] = {}
        deleted_ids: set[str] = set()

        for s in sessions:
            sid = s.session_id
            candidates: list[Path] = []
            seen: set[Path] = set()
            for sf in s.source_files:
                p = Path(sf.file_path)
                if p.exists():
                    rp = p.resolve()
                    if rp not in seen:
                        seen.add(rp)
                        candidates.append(p)
            for p in files_by_sid.get(sid, []):
                rp = p.resolve()
                if rp not in seen and p.exists():
                    seen.add(rp)
                    candidates.append(p)

            in_db = sid in db_existing
            if not candidates and not in_db:
                results.append(
                    DeleteResult(
                        harness=self.name,
                        session_id=sid,
                        title=s.title,
                        status="not_found",
                        detail=str(sessions_dir),
                    )
                )
                continue

            if options.dry_run:
                removed_paths = [str(p) for p in candidates]
                detail_parts = list(removed_paths)
                if in_db:
                    detail_parts.append(str(state_db))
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
            modes: set[str] = set()
            errs: list[str] = []
            for p in candidates:
                try:
                    ok, mode = remove_path(p, permanent=options.permanent, trash_dir=options.trash_dir)
                    if ok:
                        removed_paths.append(str(p))
                        modes.add(mode)
                except Exception as exc:
                    errs.append(f"{p}: {exc}")

            detail_parts = list(removed_paths)
            if in_db:
                detail_parts.append(str(state_db))

            deleted_ids.add(sid)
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

        if not deleted_ids or options.dry_run:
            return results

        def _mark_error(sids: set[str], err_msg: str) -> None:
            for sid in sids:
                for res in results_by_sid.get(sid, []):
                    res.status = "error"
                    res.error = f"{res.error}; {err_msg}" if res.error else err_msg

        if index_path.exists():
            try:
                raw_lines = index_path.read_text(encoding="utf-8", errors="replace").splitlines()
                kept_lines: list[str] = []
                changed = False
                for line in raw_lines:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                        if isinstance(obj, dict) and str(obj.get("id") or "") in deleted_ids:
                            changed = True
                            continue
                    except Exception:
                        pass
                    kept_lines.append(line)
                if changed:
                    if options.backup:
                        backup_file(index_path)
                    atomic_write_text(index_path, ("\n".join(kept_lines) + "\n") if kept_lines else "")
            except Exception as exc:
                _mark_error(deleted_ids, f"Failed to update {index_path.name}: {exc}")

        db_sids = deleted_ids & db_existing
        if state_db.exists() and db_sids:
            try:
                if options.backup:
                    from .t3 import backup_sqlite_db
                    backup_sqlite_db(state_db)
                conn = sqlite3.connect(str(state_db), timeout=30.0)
                conn.execute("PRAGMA busy_timeout = 10000")
                try:
                    with conn:
                        for sid in db_sids:
                            conn.execute("DELETE FROM threads WHERE id = ?", (sid,))
                finally:
                    conn.close()
            except Exception as exc:
                _mark_error(db_sids, f"Failed to clean {state_db.name}: {exc}")

        if global_state_path.exists():
            try:
                state = json.loads(global_state_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(state, dict):
                    changed = False
                    ta = state.get("thread-project-assignments")
                    if isinstance(ta, dict):
                        for sid in list(deleted_ids):
                            if sid in ta:
                                del ta[sid]
                                changed = True
                    pl = state.get("projectless-thread-ids")
                    if isinstance(pl, list):
                        new_pl = [t for t in pl if t not in deleted_ids]
                        if len(new_pl) != len(pl):
                            state["projectless-thread-ids"] = new_pl
                            changed = True
                    if changed:
                        if options.backup:
                            backup_file(global_state_path)
                        atomic_write_text(
                            global_state_path,
                            json.dumps(state, indent=2, ensure_ascii=False) + "\n",
                        )
            except Exception as exc:
                _mark_error(deleted_ids, f"Failed to update {global_state_path.name}: {exc}")

        return results
