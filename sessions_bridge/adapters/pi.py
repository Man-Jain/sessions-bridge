from __future__ import annotations

import json
import os
import re
import uuid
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


DEFAULT_PI_DIR = Path.home() / ".pi"
DEFAULT_PI_AGENT_DIR = DEFAULT_PI_DIR / "agent"
DEFAULT_PI_SESSIONS_DIR = DEFAULT_PI_AGENT_DIR / "sessions"


def encode_pi_cwd_dir(cwd: str) -> str:
    norm = os.path.normpath(cwd) if cwd else str(Path.home())
    stripped = norm.lstrip("/\\").replace("\\", "/").replace("/", "-").replace(":", "-")
    return f"--{stripped}--"


def decode_pi_cwd_dir(dirname: str) -> str:
    if dirname.startswith("--") and dirname.endswith("--") and len(dirname) > 4:
        inner = dirname[2:-2]
        return "/" + inner.replace("-", "/")
    return ""


def _extract_pi_content(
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
        elif btype == "toolCall" and include_tools:
            name = str(block.get("name") or "tool")
            cid = str(block.get("id") or "")
            args = block.get("arguments")
            body = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)
            tools.append(ToolEvent(kind="call", name=name, call_id=cid, content=body))
    return "\n".join(texts).strip(), tools, reasoning


def parse_pi_session_file(path: Path, *, options: LoadOptions) -> Optional[Session]:
    entries: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue

    if not entries:
        return None

    session_id = path.stem
    cwd = ""
    created_at = ""
    updated_at = ""
    model: Optional[str] = None
    model_provider: Optional[str] = None
    session_name: str = ""

    by_id: dict[str, dict] = {}
    ordered_ids: list[str] = []

    for rec in entries:
        rtype = rec.get("type")
        ts = normalize_iso_timestamp(rec.get("timestamp") or "")
        if ts:
            if not created_at or ts < created_at:
                created_at = ts
            if not updated_at or ts > updated_at:
                updated_at = ts

        if rtype == "session":
            if rec.get("id"):
                session_id = str(rec["id"])
            if rec.get("cwd"):
                cwd = str(rec["cwd"])
            continue

        eid = rec.get("id")
        if eid:
            by_id[str(eid)] = rec
            ordered_ids.append(str(eid))

        if rtype == "session_info" and rec.get("name"):
            session_name = str(rec["name"])
        elif rtype == "model_change":
            if rec.get("modelId"):
                model = str(rec["modelId"])
            if rec.get("provider"):
                model_provider = str(rec["provider"])

    # Walk active branch from leaf back to root via parentId if tree links exist
    branch_records: list[dict] = []
    if ordered_ids:
        cur_id: Optional[str] = ordered_ids[-1]
        visited: set[str] = set()
        chain: list[dict] = []
        while cur_id and cur_id in by_id and cur_id not in visited:
            visited.add(cur_id)
            node = by_id[cur_id]
            chain.append(node)
            pid = node.get("parentId")
            cur_id = str(pid) if pid else None
        chain.reverse()
        branch_records = chain if chain else entries
    else:
        branch_records = entries

    messages: list[ChatMessage] = []
    pending_tool_results: list[ToolEvent] = []

    for rec in branch_records:
        rtype = rec.get("type")
        ts = normalize_iso_timestamp(rec.get("timestamp") or "")
        if rtype == "compaction" and options.include_compacted:
            summary = str(rec.get("summary") or "[Context compacted]")
            messages.append(ChatMessage(role="system", text=summary, raw_text=summary, timestamp=ts))
            continue
        if rtype != "message":
            continue

        msg_obj = rec.get("message")
        if not isinstance(msg_obj, dict):
            continue
        role = str(msg_obj.get("role") or "")
        if msg_obj.get("model"):
            model = str(msg_obj["model"])
        if msg_obj.get("provider"):
            model_provider = str(msg_obj["provider"])

        if role == "toolResult":
            if options.include_tools:
                txt, _, _ = _extract_pi_content(msg_obj.get("content"), include_tools=False, include_reasoning=False)
                pending_tool_results.append(
                    ToolEvent(
                        kind="output",
                        name=str(msg_obj.get("toolName") or "tool"),
                        call_id=str(msg_obj.get("toolCallId") or ""),
                        content=txt,
                        timestamp=ts,
                    )
                )
            continue

        if role not in ("user", "assistant", "system", "developer"):
            continue
        if role in ("system", "developer") and not options.include_developer:
            continue

        raw_text, tools, reasoning = _extract_pi_content(
            msg_obj.get("content"),
            include_tools=options.include_tools,
            include_reasoning=options.include_reasoning,
        )
        for t in tools:
            if not t.timestamp:
                t.timestamp = ts
        if role == "assistant" and pending_tool_results:
            tools = pending_tool_results + tools
            pending_tool_results = []

        text = (
            raw_text
            if options.keep_boilerplate or role != "user"
            else strip_harness_boilerplate(raw_text, "pi")
        )
        if not text and not tools and not reasoning:
            continue

        messages.append(
            ChatMessage(
                role=role,
                text=text,
                raw_text=raw_text,
                timestamp=ts,
                model=model,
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

    if not cwd and path.parent.name.startswith("--"):
        cwd = decode_pi_cwd_dir(path.parent.name)

    st = path.stat()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    created_at = created_at or normalize_iso_timestamp(st.st_ctime) or now_iso
    updated_at = updated_at or normalize_iso_timestamp(st.st_mtime) or created_at
    title = session_name.strip() or derive_title(messages, f"Pi session {session_id[:8]}")

    return Session(
        session_id=session_id,
        source_harness="pi",
        title=title,
        created_at=created_at,
        updated_at=updated_at,
        cwd=cwd,
        model=model,
        model_provider=model_provider,
        source_files=[
            SourceFileInfo(
                file_path=str(path),
                size=st.st_size,
                mtime_ms=int(st.st_mtime * 1000),
            )
        ],
        messages=messages,
    )


class PiAdapter(HarnessAdapter):
    name = "pi"
    aliases = ("pi-agent", "pi-coding-agent")
    display_name = "Pi (~/.pi)"
    can_read = True
    can_write = True

    def _discover_files(self, source: Path) -> list[Path]:
        if source.is_file():
            return [source]
        if not source.exists():
            return []
        return sorted(source.rglob("*.jsonl"))

    def detect(self) -> HarnessStatus:
        binary = find_binary("pi")
        files = self._discover_files(DEFAULT_PI_SESSIONS_DIR)
        installed = DEFAULT_PI_DIR.exists() or binary is not None
        locs = [str(p) for p in (DEFAULT_PI_DIR, DEFAULT_PI_SESSIONS_DIR) if p.exists()]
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
        source = options.source or DEFAULT_PI_SESSIONS_DIR
        files = self._discover_files(source)
        sessions: list[Session] = []
        for f in files:
            sess = parse_pi_session_file(f, options=options)
            if sess:
                sessions.append(sess)
        return filter_sessions(sessions, options)

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        sessions_root = options.target or DEFAULT_PI_SESSIONS_DIR
        existing_by_id: dict[str, Path] = {}
        if sessions_root.exists():
            for p in sessions_root.rglob("*.jsonl"):
                try:
                    first = p.read_text(encoding="utf-8", errors="replace").splitlines()[0]
                    hdr = json.loads(first)
                    if hdr.get("type") == "session" and hdr.get("id"):
                        existing_by_id[str(hdr["id"])] = p
                except Exception:
                    pass

        results: list[ImportResult] = []
        for s in sessions:
            target_sid = deterministic_uuid(f"pi:{s.source_harness}", s.session_id)
            kept, _ = trim_messages(s.messages, options.max_messages)
            if not kept:
                continue

            cwd = s.cwd or str(Path.home())
            proj_dir = sessions_root / encode_pi_cwd_dir(cwd)
            created_at = normalize_iso_timestamp(s.created_at) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            updated_at = normalize_iso_timestamp(s.updated_at) or created_at
            ts_slug = created_at[:19].replace(":", "-")
            out_file = existing_by_id.get(target_sid) or (proj_dir / f"{ts_slug}_{target_sid}.jsonl")

            exists = target_sid in existing_by_id or out_file.exists()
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

            proj_dir.mkdir(parents=True, exist_ok=True)
            model_name = options.model or s.model or "claude-sonnet-4-5"
            provider = s.model_provider or "anthropic"

            lines: list[str] = [
                json.dumps(
                    {
                        "type": "session",
                        "version": 3,
                        "id": target_sid,
                        "timestamp": created_at,
                        "cwd": cwd,
                    },
                    ensure_ascii=False,
                )
            ]

            parent_id: Optional[str] = None
            info_id = f"info_{target_sid[:8]}"
            lines.append(
                json.dumps(
                    {
                        "type": "session_info",
                        "id": info_id,
                        "parentId": parent_id,
                        "timestamp": created_at,
                        "name": s.title,
                    },
                    ensure_ascii=False,
                )
            )
            parent_id = info_id

            mc_id = f"mc_{target_sid[:8]}"
            lines.append(
                json.dumps(
                    {
                        "type": "model_change",
                        "id": mc_id,
                        "parentId": parent_id,
                        "timestamp": created_at,
                        "provider": provider,
                        "modelId": model_name,
                    },
                    ensure_ascii=False,
                )
            )
            parent_id = mc_id

            for idx, msg in enumerate(kept):
                entry_id = str(uuid.uuid5(uuid.UUID(target_sid), f"pi-msg:{idx}"))[:8]
                msg_ts = normalize_iso_timestamp(msg.timestamp) or updated_at
                if msg.role == "user":
                    payload = {"role": "user", "content": msg.text}
                else:
                    blocks: list[dict] = []
                    for r in msg.reasoning:
                        blocks.append({"type": "thinking", "thinking": r})
                    for t in msg.tools:
                        if t.kind == "call":
                            try:
                                parsed = json.loads(t.content) if t.content.startswith("{") else {"input": t.content}
                            except Exception:
                                parsed = {"input": t.content}
                            blocks.append(
                                {
                                    "type": "toolCall",
                                    "id": t.call_id or f"call_{idx}",
                                    "name": t.name,
                                    "arguments": parsed,
                                }
                            )
                    blocks.append({"type": "text", "text": msg.text})
                    payload = {
                        "role": "assistant",
                        "content": blocks,
                        "provider": provider,
                        "model": msg.model or model_name,
                    }

                lines.append(
                    json.dumps(
                        {
                            "type": "message",
                            "id": entry_id,
                            "parentId": parent_id,
                            "timestamp": msg_ts,
                            "message": payload,
                        },
                        ensure_ascii=False,
                    )
                )
                parent_id = entry_id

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
