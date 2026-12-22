from __future__ import annotations

import json
import os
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
    deterministic_uuid,
    filter_sessions,
    find_binary,
    trim_messages,
)


DEFAULT_CURSOR_DIR = Path.home() / ".cursor"
DEFAULT_CURSOR_PROJECTS_DIR = DEFAULT_CURSOR_DIR / "projects"
DEFAULT_GROK_DAEMON_SESSIONS = Path.home() / ".grok" / "agent-host-daemon" / "sessions"


def encode_cursor_project_slug(cwd: str) -> str:
    norm = os.path.normpath(cwd) if cwd else str(Path.home())
    return norm.lstrip("/\\").replace("\\", "/").replace("/", "-").replace(":", "-")


def decode_cursor_project_slug(slug: str) -> str:
    # Heuristic fallback when meta.json is absent: match longest existing path prefix
    parts = slug.split("-")
    cur = Path("/")
    i = 0
    while i < len(parts):
        matched = False
        # Try greedy longest match across hyphenated directory names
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


def _load_grok_daemon_meta() -> dict[str, dict]:
    meta: dict[str, dict] = {}
    if not DEFAULT_GROK_DAEMON_SESSIONS.exists():
        return meta
    for mfile in DEFAULT_GROK_DAEMON_SESSIONS.glob("*/meta.json"):
        try:
            d = json.loads(mfile.read_text(encoding="utf-8", errors="replace"))
            sid = d.get("sessionId") or mfile.parent.name
            meta[str(sid)] = d
        except Exception:
            continue
    return meta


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
            if options.keep_boilerplate or role != "user"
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


class CursorAdapter(HarnessAdapter):
    name = "cursor"
    aliases = ("cursor-agent",)
    display_name = "Cursor (~/.cursor)"
    can_read = True
    can_write = True

    def _discover_files(self, source: Path) -> list[Path]:
        if source.is_file():
            return [source]
        if not source.exists():
            return []
        return sorted(source.glob("*/agent-transcripts/*/*.jsonl"))

    def detect(self) -> HarnessStatus:
        binary = find_binary("cursor")
        app_exists = Path("/Applications/Cursor.app").exists()
        files = self._discover_files(DEFAULT_CURSOR_PROJECTS_DIR)
        installed = DEFAULT_CURSOR_DIR.exists() or binary is not None or app_exists
        locs = [str(p) for p in (DEFAULT_CURSOR_DIR, DEFAULT_CURSOR_PROJECTS_DIR) if p.exists()]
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
        source = options.source or DEFAULT_CURSOR_PROJECTS_DIR
        files = self._discover_files(source)
        if not files:
            return []
        dmeta = _load_grok_daemon_meta()
        sessions: list[Session] = []
        for f in files:
            sid = f.parent.name
            sess = parse_cursor_transcript(f, options=options, daemon_meta=dmeta.get(sid))
            if sess:
                sessions.append(sess)
        return filter_sessions(sessions, options)

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        projects_dir = options.target or DEFAULT_CURSOR_PROJECTS_DIR
        results: list[ImportResult] = []

        for s in sessions:
            target_sid = deterministic_uuid(f"cursor:{s.source_harness}", s.session_id)
            kept, _ = trim_messages(s.messages, options.max_messages)
            if not kept:
                continue

            cwd = s.cwd or str(Path.home())
            slug = encode_cursor_project_slug(cwd)
            out_file = projects_dir / slug / "agent-transcripts" / target_sid / f"{target_sid}.jsonl"

            exists = out_file.exists()
            if exists and not options.overwrite:
                results.append(
                    ImportResult(
                        target_harness=self.name,
                        source_harness=s.source_harness,
                        session_id=s.session_id,
                        target_id=target_sid,
                        title=s.title,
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
                        source_harness=s.source_harness,
                        session_id=s.session_id,
                        target_id=target_sid,
                        title=s.title,
                        status="dry_run",
                        message_count=len(kept),
                        detail=str(out_file),
                    )
                )
                continue

            out_file.parent.mkdir(parents=True, exist_ok=True)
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
            out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            results.append(
                ImportResult(
                    target_harness=self.name,
                    source_harness=s.source_harness,
                    session_id=s.session_id,
                    target_id=target_sid,
                    title=s.title,
                    status="overwritten" if exists else "imported",
                    message_count=len(kept),
                    detail=str(out_file),
                )
            )

        return results
