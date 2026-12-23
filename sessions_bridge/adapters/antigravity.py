from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from ..exporters import export_sessions, render_markdown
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


def _parse_workspace_uris(raw: str) -> str:
    if not raw:
        return ""
    try:
        uris = json.loads(raw)
        if isinstance(uris, list) and uris:
            first = str(uris[0])
            if first.startswith("file://"):
                return urllib.parse.unquote(first[len("file://") :])
            return first
    except Exception:
        pass
    return ""


def _load_summaries_map(root: Path) -> dict[str, dict]:
    db_path = root / "conversation_summaries.db"
    if not db_path.exists():
        return {}
    out: dict[str, dict] = {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        for cid, title, preview, lmt, workspace_uris, project_id, parent_id in conn.execute(
            """
            SELECT conversation_id, title, preview, last_modified_time, workspace_uris, project_id, parent_conversation_id
            FROM conversation_summaries
            """
        ):
            out[cid] = {
                "title": title or preview or "",
                "last_modified_time": normalize_iso_timestamp(lmt),
                "cwd": _parse_workspace_uris(workspace_uris),
                "project_id": project_id or "",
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
        mode = options.mode or "bundle"
        bundle_dir = options.target or DEFAULT_AGY_BUNDLE_DIR
        model = options.model or "flash"
        results: list[ImportResult] = []

        if mode == "bundle":
            if options.dry_run:
                for s in sessions:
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

            exported = export_sessions(sessions, bundle_dir, fmt="md", write_index=True)
            for s, row in zip(sessions, exported):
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
                    "(or use --mode cli / --mode bundle)."
                )
            for s in sessions:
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
            for s in sessions:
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
                            detail=f"{agy_bin} (--model {cli_model})",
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
