from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

from .model import ChatMessage, Session


ROLE_LABELS = {
    "user": "User",
    "assistant": "Assistant",
    "developer": "Developer",
    "system": "System",
}


def slugify(text: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    if not slug:
        slug = "chat"
    return slug[:max_len].strip("-") or "chat"


def session_base_filename(session: Session, *, include_harness: bool = True) -> str:
    date_part = (session.created_at or session.updated_at or "unknown-date")[:10]
    short_id = re.sub(r"[^a-zA-Z0-9_-]", "", session.session_id)[:10] or "session"
    prefix = f"{date_part}_{session.source_harness}_" if include_harness and session.source_harness else f"{date_part}_"
    return f"{prefix}{slugify(session.title)}_{short_id}"


def _yaml_escape(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_markdown(session: Session, *, max_tool_chars: int = 2000) -> str:
    lines: list[str] = [
        "---",
        f"session_id: {_yaml_escape(session.session_id)}",
        f"harness: {_yaml_escape(session.source_harness)}",
        f"title: {_yaml_escape(session.title)}",
        f"created_at: {_yaml_escape(session.created_at)}",
        f"updated_at: {_yaml_escape(session.updated_at)}",
        f"cwd: {_yaml_escape(session.cwd)}",
        f"model: {_yaml_escape(session.model or '')}",
        f"model_provider: {_yaml_escape(session.model_provider or '')}",
        f"message_count: {len(session.messages)}",
        "---",
        "",
        f"# {session.title}",
        "",
        f"- **Harness**: `{session.source_harness}`",
        f"- **Session ID**: `{session.session_id}`",
        f"- **Created**: `{session.created_at}`",
        f"- **Updated**: `{session.updated_at}`",
    ]
    if session.cwd:
        lines.append(f"- **Workspace**: `{session.cwd}`")
    if session.model:
        lines.append(f"- **Model**: `{session.model}`")
    lines.append("")
    lines.append("---")
    lines.append("")

    for msg in session.messages:
        label = ROLE_LABELS.get(msg.role, msg.role.title())
        ts_suffix = f" ({msg.timestamp})" if msg.timestamp else ""
        lines.append(f"## {label}{ts_suffix}")
        lines.append("")
        if msg.reasoning:
            lines.append("<details>")
            lines.append("<summary>Reasoning summary</summary>")
            lines.append("")
            for r in msg.reasoning:
                lines.append(r.strip())
                lines.append("")
            lines.append("</details>")
            lines.append("")
        if msg.tools:
            lines.append("<details>")
            lines.append(f"<summary>Tool calls ({len(msg.tools)})</summary>")
            lines.append("")
            for t in msg.tools:
                body = t.content
                if len(body) > max_tool_chars:
                    body = body[:max_tool_chars] + "\n... [truncated]"
                lines.append(f"- **{t.kind.upper()} `{t.name}`** (`{t.timestamp}`)")
                if body:
                    lines.append("```text")
                    lines.append(body)
                    lines.append("```")
            lines.append("</details>")
            lines.append("")
        if msg.text:
            lines.append(msg.text)
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_plaintext(session: Session, *, max_tool_chars: int = 2000) -> str:
    sep = "=" * 72
    lines: list[str] = [
        sep,
        f"Harness:    {session.source_harness}",
        f"Title:      {session.title}",
        f"Session ID: {session.session_id}",
        f"Created:    {session.created_at}",
        f"Updated:    {session.updated_at}",
    ]
    if session.cwd:
        lines.append(f"Workspace:  {session.cwd}")
    if session.model:
        lines.append(f"Model:      {session.model}")
    lines.append(sep)
    lines.append("")

    for msg in session.messages:
        label = ROLE_LABELS.get(msg.role, msg.role.title()).upper()
        header = f"[{msg.timestamp}] {label}:" if msg.timestamp else f"{label}:"
        lines.append(header)
        if msg.tools:
            for t in msg.tools:
                body = t.content
                if len(body) > max_tool_chars:
                    body = body[:max_tool_chars] + "\n... [truncated]"
                lines.append(f"  [tool:{t.kind} {t.name}] {body}")
        if msg.text:
            lines.append(msg.text)
        lines.append("")
        lines.append("-" * 40)
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_json(session: Session) -> str:
    payload = {
        "session_id": session.session_id,
        "source_harness": session.source_harness,
        "title": session.title,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "cwd": session.cwd,
        "model": session.model,
        "model_provider": session.model_provider,
        "originator": session.originator,
        "cli_version": session.cli_version,
        "metadata": session.metadata,
        "source_files": [
            {"file_path": sf.file_path, "size": sf.size, "mtime_ms": sf.mtime_ms}
            for sf in session.source_files
        ],
        "messages": [
            {
                "role": m.role,
                "timestamp": m.timestamp,
                "text": m.text,
                "phase": m.phase,
                "model": m.model,
                "images": m.images,
                "reasoning": m.reasoning,
                "tools": [
                    {
                        "kind": t.kind,
                        "name": t.name,
                        "call_id": t.call_id,
                        "content": t.content,
                        "timestamp": t.timestamp,
                    }
                    for t in m.tools
                ],
            }
            for m in session.messages
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def export_sessions(
    sessions: Iterable[Session],
    output_dir: Path,
    *,
    fmt: str = "both",  # "md" | "txt" | "both" | "json" | "all"
    write_index: bool = True,
) -> list[dict]:
    output_dir.mkdir(parents=True, exist_ok=True)
    exported: list[dict] = []
    used_names: set[str] = set()

    for s in sessions:
        base = session_base_filename(s)
        candidate = base
        idx = 2
        while candidate in used_names:
            candidate = f"{base}_{idx}"
            idx += 1
        used_names.add(candidate)

        files_written: list[str] = []
        if fmt in ("md", "both", "all"):
            p = output_dir / f"{candidate}.md"
            p.write_text(render_markdown(s), encoding="utf-8")
            files_written.append(str(p))
        if fmt in ("txt", "both", "all"):
            p = output_dir / f"{candidate}.txt"
            p.write_text(render_plaintext(s), encoding="utf-8")
            files_written.append(str(p))
        if fmt in ("json", "all"):
            p = output_dir / f"{candidate}.json"
            p.write_text(render_json(s), encoding="utf-8")
            files_written.append(str(p))

        exported.append(
            {
                "session_id": s.session_id,
                "source_harness": s.source_harness,
                "title": s.title,
                "created_at": s.created_at,
                "updated_at": s.updated_at,
                "cwd": s.cwd,
                "model": s.model,
                "message_count": len(s.messages),
                "files": files_written,
            }
        )

    if write_index:
        index_lines = [
            "# Exported Agent Sessions",
            "",
            f"Total sessions: {len(exported)}",
            "",
            "| Harness | Updated | Title | Workspace | Messages | File |",
            "| --- | --- | --- | --- | ---: | --- |",
        ]
        for row in exported:
            primary = Path(row["files"][0]).name if row["files"] else ""
            title = row["title"].replace("|", "\\|")
            cwd = (row["cwd"] or "").replace("|", "\\|")
            link = f"[{primary}](./{primary})" if primary else ""
            index_lines.append(
                f"| `{row['source_harness']}` | `{row['updated_at'][:19]}` | {title} | `{cwd}` | {row['message_count']} | {link} |"
            )
        (output_dir / "INDEX.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")
        (output_dir / "manifest.json").write_text(
            json.dumps(exported, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    return exported


_MD_HEADING_RE = re.compile(
    r"^##\s+(User|Assistant|Developer|System)(?:\s+\(([^)]+)\))?\s*$",
    re.MULTILINE,
)
_TXT_HEADING_RE = re.compile(
    r"^(?:\[([^\]]+)\]\s+)?(USER|ASSISTANT|DEVELOPER|SYSTEM):\s*$",
    re.MULTILINE,
)


def parse_exported_chat(path: Path) -> Session:
    """Re-parse an exported .md, .txt, or .json chat file into a canonical Session."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        d = json.loads(text)
        return Session(
            session_id=d["session_id"],
            source_harness=d.get("source_harness") or d.get("harness") or "exports",
            title=d.get("title") or path.stem,
            created_at=d.get("created_at") or "",
            updated_at=d.get("updated_at") or "",
            cwd=d.get("cwd") or "",
            model=d.get("model"),
            model_provider=d.get("model_provider"),
            originator=d.get("originator"),
            cli_version=d.get("cli_version"),
            metadata=d.get("metadata") or {},
            messages=[
                ChatMessage(
                    role=m["role"],
                    text=m.get("text") or "",
                    timestamp=m.get("timestamp") or "",
                    phase=m.get("phase"),
                    model=m.get("model"),
                    reasoning=m.get("reasoning") or [],
                    images=m.get("images") or [],
                )
                for m in d.get("messages", [])
            ],
        )

    meta: dict[str, str] = {}
    body = text
    if path.suffix == ".md" and text.startswith("---\n"):
        end_idx = text.find("\n---\n", 4)
        if end_idx != -1:
            fm = text[4:end_idx]
            body = text[end_idx + 5 :]
            for line in fm.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    v = v.strip()
                    if v.startswith('"') and v.endswith('"'):
                        try:
                            v = json.loads(v)
                        except Exception:
                            v = v[1:-1]
                    meta[k.strip()] = v

    messages: list[ChatMessage] = []
    if path.suffix == ".md":
        matches = list(_MD_HEADING_RE.finditer(body))
        for i, m in enumerate(matches):
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
            chunk = body[start:end].strip()
            chunk = re.sub(r"<details>.*?</details>", "", chunk, flags=re.DOTALL).strip()
            if chunk:
                messages.append(
                    ChatMessage(
                        role=m.group(1).lower(),
                        text=chunk,
                        timestamp=(m.group(2) or "").strip(),
                    )
                )
    else:
        for line in body.splitlines()[:14]:
            if ":" in line and not line.startswith("["):
                k, v = line.split(":", 1)
                kl = k.strip().lower()
                if kl in ("harness", "title", "session id", "created", "updated", "workspace", "model"):
                    meta[kl.replace(" ", "_")] = v.strip()
        matches = list(_TXT_HEADING_RE.finditer(body))
        for i, m in enumerate(matches):
            start = m.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
            chunk = body[start:end].strip()
            chunk = re.sub(r"\n*-{40}\s*$", "", chunk).strip()
            if chunk:
                messages.append(
                    ChatMessage(
                        role=m.group(2).lower(),
                        text=chunk,
                        timestamp=(m.group(1) or "").strip(),
                    )
                )

    sid = meta.get("session_id") or path.stem
    harness = meta.get("harness") or meta.get("source_harness") or "exports"
    title = meta.get("title") or path.stem
    created_at = meta.get("created_at") or meta.get("created") or ""
    updated_at = meta.get("updated_at") or meta.get("updated") or created_at
    cwd = meta.get("cwd") or meta.get("workspace") or ""
    model = meta.get("model") or None
    return Session(
        session_id=sid,
        source_harness=harness,
        title=title,
        created_at=created_at,
        updated_at=updated_at,
        cwd=cwd,
        model=model,
        model_provider=meta.get("model_provider") or None,
        messages=messages,
    )
