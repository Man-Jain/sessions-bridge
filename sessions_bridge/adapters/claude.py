from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..import_pipeline import atomic_write_text, backup_file, prepare_sessions_for_target, remove_path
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


DEFAULT_CLAUDE_DIR = Path.home() / ".claude"
DEFAULT_CLAUDE_PROJECTS_DIR = DEFAULT_CLAUDE_DIR / "projects"


def encode_claude_project_slug(cwd: str) -> str:
    norm = os.path.normpath(cwd) if cwd else str(Path.home())
    # Claude Code replaces '/', '\', ':', and '.' or '_' depending on version; standard POSIX slug is leading '-' + '/' -> '-'
    slug = norm.replace("\\", "/").replace("/", "-").replace("_", "-")
    if not slug.startswith("-"):
        slug = "-" + slug
    return slug


def decode_claude_project_slug(slug: str) -> str:
    if not slug.startswith("-"):
        return slug
    parts = slug[1:].split("-")
    cur = Path("/")
    i = 0
    while i < len(parts):
        matched = False
        if cur.is_dir():
            for end in range(len(parts), i, -1):
                seps = ("-", "_", ".") if end > i + 1 else ("-",)
                for sep in seps:
                    name = sep.join(parts[i:end])
                    if not name:
                        continue
                    candidate = cur / name
                    if candidate.exists():
                        cur = candidate
                        i = end
                        matched = True
                        break
                if matched:
                    break
        if not matched:
            cur = cur / parts[i]
            i += 1
    return str(cur)


def _extract_claude_content(
    content: object,
    *,
    include_tools: bool,
    include_reasoning: bool,
) -> tuple[str, list[ToolEvent], list[str]]:
    if isinstance(content, str):
        return content, [], []
    if not isinstance(content, list):
        return "", [], []

    texts: list[str] = []
    tools: list[ToolEvent] = []
    reasoning: list[str] = []

    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            t = block.get("text")
            if isinstance(t, str) and t:
                texts.append(t)
        elif btype == "thinking" and include_reasoning:
            t = block.get("thinking") or block.get("text")
            if isinstance(t, str) and t:
                reasoning.append(t)
        elif btype == "tool_use" and include_tools:
            name = str(block.get("name") or "tool")
            cid = str(block.get("id") or "")
            inp = block.get("input")
            body = inp if isinstance(inp, str) else json.dumps(inp or {}, ensure_ascii=False)
            tools.append(ToolEvent(kind="call", name=name, call_id=cid, content=body))
        elif btype == "tool_result" and include_tools:
            cid = str(block.get("tool_use_id") or "")
            raw_out = block.get("content")
            if isinstance(raw_out, list):
                body = "\n".join(
                    b.get("text", "") for b in raw_out if isinstance(b, dict) and b.get("text")
                )
            elif isinstance(raw_out, str):
                body = raw_out
            else:
                body = json.dumps(raw_out or "", ensure_ascii=False)
            tools.append(ToolEvent(kind="output", name="tool_result", call_id=cid, content=body))

    return "\n".join(texts).strip(), tools, reasoning


def _load_sessions_index(project_dir: Path) -> dict[str, dict]:
    idx_file = project_dir / "sessions-index.json"
    if not idx_file.exists():
        return {}
    try:
        data = json.loads(idx_file.read_text(encoding="utf-8", errors="replace"))
        entries = data.get("entries") if isinstance(data, dict) else data
        if not isinstance(entries, list):
            return {}
        return {
            str(e["sessionId"]): e
            for e in entries
            if isinstance(e, dict) and e.get("sessionId")
        }
    except Exception:
        return {}


def parse_claude_session_file(
    path: Path,
    *,
    options: LoadOptions,
    index_entry: Optional[dict] = None,
) -> Optional[Session]:
    records: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    if not records:
        return None

    session_id = path.stem
    cwd = ""
    model: Optional[str] = None
    cli_version: Optional[str] = None
    created_at = ""
    updated_at = ""
    summary_title = ""
    messages: list[ChatMessage] = []
    pending_tool_results: list[ToolEvent] = []

    for rec in records:
        rtype = rec.get("type")
        if rtype == "summary" and rec.get("summary"):
            summary_title = str(rec["summary"])
            continue
        if rec.get("isSidechain") and not options.include_subagents:
            continue
        if rec.get("isMeta") and not options.include_developer:
            continue

        if rec.get("sessionId"):
            session_id = str(rec["sessionId"])
        if rec.get("cwd") and not cwd:
            cwd = str(rec["cwd"])
        if rec.get("version") and not cli_version:
            cli_version = str(rec["version"])

        ts = normalize_iso_timestamp(rec.get("timestamp") or "")
        if ts:
            if not created_at or ts < created_at:
                created_at = ts
            if not updated_at or ts > updated_at:
                updated_at = ts

        if rtype not in ("user", "assistant", "system"):
            continue
        if rtype == "system" and not options.include_developer:
            continue

        msg_obj = rec.get("message")
        if not isinstance(msg_obj, dict):
            continue
        role = str(msg_obj.get("role") or rtype)
        msg_model = msg_obj.get("model")
        if isinstance(msg_model, str) and msg_model:
            model = msg_model

        raw_text, tools, reasoning = _extract_claude_content(
            msg_obj.get("content"),
            include_tools=options.include_tools,
            include_reasoning=options.include_reasoning,
        )
        for t in tools:
            if not t.timestamp:
                t.timestamp = ts

        # In Claude Code, tool_result arrives as a role="user" message containing only tool_result blocks
        if role == "user" and not raw_text and tools:
            pending_tool_results.extend(tools)
            continue

        text = (
            raw_text
            if options.keep_boilerplate
            else strip_harness_boilerplate(raw_text, "claude")
        )
        if not text and not tools and not reasoning:
            continue

        if role == "assistant" and pending_tool_results:
            tools = pending_tool_results + tools
            pending_tool_results = []

        messages.append(
            ChatMessage(
                role=role,
                text=text,
                raw_text=raw_text,
                timestamp=ts,
                model=msg_model if isinstance(msg_model, str) else model,
                tools=tools,
                reasoning=reasoning,
            )
        )

    if pending_tool_results and options.include_tools:
        messages.append(
            ChatMessage(
                role="assistant",
                text="(tool results)",
                timestamp=updated_at or created_at,
                model=model,
                tools=pending_tool_results,
            )
        )

    if not messages:
        return None

    if not cwd and index_entry and index_entry.get("projectPath"):
        cwd = str(index_entry["projectPath"])
    if not cwd and path.parent.parent.name == "projects":
        cwd = decode_claude_project_slug(path.parent.name)

    st = path.stat()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    created_at = created_at or normalize_iso_timestamp(st.st_ctime) or now_iso
    updated_at = updated_at or normalize_iso_timestamp(st.st_mtime) or created_at

    title = (
        (index_entry or {}).get("summary")
        or (index_entry or {}).get("firstPrompt")
        or summary_title
        or derive_title(messages, f"Claude session {session_id[:8]}")
    )
    title = re.sub(r"\s+", " ", str(title)).strip()
    if len(title) > 80:
        title = title[:80] + "..."

    return Session(
        session_id=session_id,
        source_harness="claude",
        title=title,
        created_at=created_at,
        updated_at=updated_at,
        cwd=cwd,
        model=model,
        model_provider="anthropic",
        cli_version=cli_version,
        source_files=[
            SourceFileInfo(
                file_path=str(path),
                size=st.st_size,
                mtime_ms=int(st.st_mtime * 1000),
            )
        ],
        messages=messages,
    )


class ClaudeAdapter(HarnessAdapter):
    name = "claude"
    aliases = ("claude-code", "claudecode")
    display_name = "Claude Code (~/.claude)"
    can_read = True
    can_write = True

    def _discover_files(self, source: Path) -> list[Path]:
        if source.is_file():
            return [source]
        if not source.exists():
            return []
        files: list[Path] = []
        for p in source.rglob("*.jsonl"):
            if p.name.startswith("agent-"):
                continue
            files.append(p)
        files.sort()
        return files

    def detect(self) -> HarnessStatus:
        claude_dir = DEFAULT_CLAUDE_DIR
        projects_dir = DEFAULT_CLAUDE_PROJECTS_DIR
        binary = find_binary("claude")
        files = self._discover_files(projects_dir)
        installed = claude_dir.exists() or binary is not None
        locs = [str(p) for p in (claude_dir, projects_dir) if p.exists()]
        return HarnessStatus(
            name=self.name,
            display_name=self.display_name,
            installed=installed,
            can_read=True,
            can_write=True,
            session_count=len(files),
            locations=locs,
            binary=binary,
        )

    def load_sessions(self, options: LoadOptions) -> list[Session]:
        source = options.source or DEFAULT_CLAUDE_PROJECTS_DIR
        files = self._discover_files(source)
        if not files:
            return []

        index_cache: dict[Path, dict[str, dict]] = {}
        sessions: list[Session] = []
        for f in files:
            idx_map = index_cache.setdefault(f.parent, _load_sessions_index(f.parent))
            sess = parse_claude_session_file(f, options=options, index_entry=idx_map.get(f.stem))
            if sess:
                sessions.append(sess)
        return filter_sessions(sessions, options)

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        claude_home = options.target or DEFAULT_CLAUDE_DIR
        projects_dir = claude_home / "projects"
        prepared = prepare_sessions_for_target(sessions, self.name, options)
        results: list[ImportResult] = []

        for prep in prepared:
            target_sid = prep.target_id
            kept = prep.messages
            cwd = prep.cwd
            slug = encode_claude_project_slug(cwd)
            proj_dir = projects_dir / slug
            out_file = proj_dir / f"{target_sid}.jsonl"

            exists = out_file.exists()
            if exists and not options.overwrite:
                results.append(
                    ImportResult(
                        target_harness=self.name,
                        source_harness=prep.source_harness,
                        session_id=prep.session_id,
                        target_id=target_sid,
                        title=prep.title,
                        status="skipped_existing",
                        message_count=len(kept),
                        detail=str(out_file),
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
                        detail=str(out_file),
                    )
                )
                continue

            proj_dir.mkdir(parents=True, exist_ok=True)
            created_at = prep.created_at
            updated_at = prep.updated_at
            model_name = prep.target_model

            parent_uuid: Optional[str] = None
            lines: list[str] = []
            first_prompt = ""

            for idx, msg in enumerate(kept):
                msg_uuid = str(uuid.uuid5(uuid.UUID(target_sid), f"msg:{idx}"))
                msg_ts = msg.timestamp or updated_at
                if msg.role == "user" and not first_prompt:
                    first_prompt = msg.text

                if msg.role == "user":
                    message_payload = {"role": "user", "content": msg.text}
                else:
                    blocks: list[dict] = []
                    for r in msg.reasoning:
                        blocks.append({"type": "thinking", "thinking": r})
                    for t in msg.tools:
                        if t.kind == "call":
                            try:
                                parsed_in = json.loads(t.content) if t.content.startswith("{") else {"input": t.content}
                            except Exception:
                                parsed_in = {"input": t.content}
                            blocks.append(
                                {
                                    "type": "tool_use",
                                    "id": t.call_id or f"toolu_{idx}",
                                    "name": t.name,
                                    "input": parsed_in,
                                }
                            )
                    blocks.append({"type": "text", "text": msg.text})
                    message_payload = {
                        "role": "assistant",
                        "model": msg.model if (msg.model and msg.model.startswith("claude-")) else model_name,
                        "content": blocks,
                    }

                rec = {
                    "parentUuid": parent_uuid,
                    "isSidechain": False,
                    "userType": "external",
                    "cwd": cwd,
                    "sessionId": target_sid,
                    "version": "2.1.0",
                    "type": "user" if msg.role == "user" else "assistant",
                    "message": message_payload,
                    "uuid": msg_uuid,
                    "timestamp": msg_ts,
                }
                lines.append(json.dumps(rec, ensure_ascii=False))
                parent_uuid = msg_uuid

            atomic_write_text(out_file, "\n".join(lines) + "\n")

            # Update sessions-index.json
            idx_path = proj_dir / "sessions-index.json"
            idx_data: dict = {"version": 1, "entries": []}
            if idx_path.exists():
                try:
                    loaded = json.loads(idx_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("entries"), list):
                        idx_data = loaded
                except Exception:
                    pass
            entries = [e for e in idx_data["entries"] if e.get("sessionId") != target_sid]
            entries.append(
                {
                    "sessionId": target_sid,
                    "fullPath": str(out_file),
                    "fileMtime": int(out_file.stat().st_mtime * 1000),
                    "firstPrompt": first_prompt[:200] or prep.title,
                    "summary": prep.title,
                    "messageCount": len(kept),
                    "created": created_at,
                    "modified": updated_at,
                    "projectPath": cwd,
                    "isSidechain": False,
                }
            )
            idx_data["entries"] = entries
            atomic_write_text(idx_path, json.dumps(idx_data, indent=2, ensure_ascii=False) + "\n")

            results.append(
                ImportResult(
                    target_harness=self.name,
                    source_harness=prep.source_harness,
                    session_id=prep.session_id,
                    target_id=target_sid,
                    title=prep.title,
                    status="overwritten" if exists else "imported",
                    message_count=len(kept),
                    detail=str(out_file),
                )
            )

        return results

    def delete_sessions(self, sessions: list[Session], options: DeleteOptions) -> list[DeleteResult]:
        if options.target is not None:
            t = options.target
            if t.is_file():
                projects_dir = t.parent
            elif (t / "projects").exists():
                projects_dir = t / "projects"
            else:
                projects_dir = t
        else:
            projects_dir = DEFAULT_CLAUDE_PROJECTS_DIR

        files_by_sid: dict[str, list[Path]] = {}
        if projects_dir.exists():
            for p in self._discover_files(projects_dir):
                files_by_sid.setdefault(p.stem, []).append(p)

        results: list[DeleteResult] = []
        results_by_sid: dict[str, list[DeleteResult]] = {}
        index_cleanup: dict[Path, set[str]] = {}

        for s in sessions:
            sid = s.session_id
            candidates: list[Path] = []
            seen: set[Path] = set()

            def _add(p: Path) -> None:
                if not p.exists():
                    return
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    candidates.append(p)

            for sf in s.source_files:
                p = Path(sf.file_path)
                if p.exists() and p.suffix == ".jsonl":
                    _add(p)
                    sib = p.parent / sid
                    if sib.is_dir():
                        _add(sib)
            for p in files_by_sid.get(sid, []):
                if p.exists():
                    _add(p)
                    sib = p.parent / sid
                    if sib.is_dir():
                        _add(sib)

            # Also pick up orphaned sibling <session_id>/ directories even if .jsonl is already gone
            if projects_dir.exists():
                direct_sib = projects_dir / sid
                if direct_sib.is_dir():
                    _add(direct_sib)
                for sib in projects_dir.glob(f"*/{sid}"):
                    if sib.is_dir():
                        _add(sib)

            if not candidates:
                results.append(
                    DeleteResult(
                        harness=self.name,
                        session_id=sid,
                        title=s.title,
                        status="not_found",
                        detail=str(projects_dir),
                    )
                )
                continue

            if options.dry_run:
                results.append(
                    DeleteResult(
                        harness=self.name,
                        session_id=sid,
                        title=s.title,
                        status="dry_run",
                        detail=", ".join(str(p) for p in candidates),
                        removed_paths=[str(p) for p in candidates],
                    )
                )
                continue

            removed_paths: list[str] = []
            modes: set[str] = set()
            errs: list[str] = []
            for p in candidates:
                index_cleanup.setdefault(p.parent, set()).add(sid)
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

        for proj_dir, removed_sids in index_cleanup.items():
            idx_path = proj_dir / "sessions-index.json"
            if not idx_path.exists():
                continue
            try:
                loaded = json.loads(idx_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("entries"), list):
                    before = len(loaded["entries"])
                    loaded["entries"] = [
                        e for e in loaded["entries"] if e.get("sessionId") not in removed_sids
                    ]
                    if len(loaded["entries"]) != before:
                        if options.backup:
                            backup_file(idx_path)
                        atomic_write_text(idx_path, json.dumps(loaded, indent=2, ensure_ascii=False) + "\n")
            except Exception as exc:
                err_msg = f"Failed to update {idx_path.name}: {exc}"
                for sid in removed_sids:
                    for res in results_by_sid.get(sid, []):
                        res.status = "error"
                        res.error = f"{res.error}; {err_msg}" if res.error else err_msg

        return results
