from __future__ import annotations

import dataclasses
import re
from datetime import datetime, timezone
from typing import Any, Optional


BOILERPLATE_TAG_PATTERNS = [
    # Codex
    re.compile(r"<environment_context>.*?</environment_context>", re.DOTALL),
    re.compile(r"<permissions instructions>.*?</permissions instructions>", re.DOTALL),
    re.compile(r"<collaboration_mode>.*?</collaboration_mode>", re.DOTALL),
    re.compile(r"<INSTRUCTIONS>.*?</INSTRUCTIONS>", re.DOTALL),
    re.compile(r"<app-context>.*?</app-context>", re.DOTALL),
    re.compile(r"<user_instructions>.*?</user_instructions>", re.DOTALL),
    re.compile(r"<external_codex_apps_open_page[^>]*>.*?</external_codex_apps_open_page>", re.DOTALL),
    re.compile(r"<in-app-browser-context[^>]*>.*?</in-app-browser-context>", re.DOTALL),
    re.compile(r"<response-annotations[^>]*>.*?</response-annotations>", re.DOTALL),
    re.compile(r"<image\b[^>]*>.*?</image>", re.DOTALL),
    # Antigravity / T3
    re.compile(r"<t3_code_instructions>.*?</t3_code_instructions>", re.DOTALL),
    re.compile(r"<t3_context[^>]*>.*?</t3_context>", re.DOTALL),
    re.compile(r"<assistant_citations[^>]*>.*?</assistant_citations>", re.DOTALL),
    re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL),
    re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.DOTALL),
    re.compile(r"<runtime_info>.*?</runtime_info>", re.DOTALL),
    # Claude Code / Cursor / Grok Build
    re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL),
    re.compile(r"<system_reminder>.*?</system_reminder>", re.DOTALL),
    re.compile(r"<user_info>.*?</user_info>", re.DOTALL),
    re.compile(r"<git_status>.*?</git_status>", re.DOTALL),
    re.compile(r"<ide_opened_file>.*?</ide_opened_file>", re.DOTALL),
    re.compile(r"<ide_selection>.*?</ide_selection>", re.DOTALL),
    re.compile(r"<timestamp>.*?</timestamp>", re.DOTALL),
    re.compile(r"<message_address>.*?</message_address>", re.DOTALL),
    re.compile(r"<open_and_recently_viewed_files>.*?</open_and_recently_viewed_files>", re.DOTALL),
]

AGENTS_MD_PREFIX_RE = re.compile(
    r"^#\s*AGENTS\.md instructions for .*?\n\n(?=<INSTRUCTIONS>|\Z)",
    re.DOTALL,
)
USER_REQUEST_WRAPPER_RE = re.compile(r"</?USER_REQUEST>", re.IGNORECASE)
USER_REQUEST_LOWER_RE = re.compile(r"</?user_request>", re.IGNORECASE)
USER_QUERY_WRAPPER_RE = re.compile(r"</?user_query>", re.IGNORECASE)
HEARTBEAT_BLOCK_RE = re.compile(r"<heartbeat>(.*?)</heartbeat>", re.DOTALL)
HEARTBEAT_INSTRUCTIONS_RE = re.compile(r"<instructions>(.*?)</instructions>", re.DOTALL)
HEARTBEAT_MESSAGE_RE = re.compile(r"<message>(.*?)</message>", re.DOTALL)
HEARTBEAT_DECISION_RE = re.compile(r"<decision>(.*?)</decision>", re.DOTALL)
QUESTION_REPLY_RE = re.compile(r"</?send_user_message_question_reply>", re.IGNORECASE)


@dataclasses.dataclass
class ToolEvent:
    kind: str  # "call" | "output"
    name: str
    call_id: str
    content: str
    timestamp: str = ""


@dataclasses.dataclass
class ChatMessage:
    role: str  # "user" | "assistant" | "developer" | "system"
    text: str
    timestamp: str = ""
    raw_text: str = ""
    phase: Optional[str] = None
    model: Optional[str] = None
    tools: list[ToolEvent] = dataclasses.field(default_factory=list)
    reasoning: list[str] = dataclasses.field(default_factory=list)
    images: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class SourceFileInfo:
    file_path: str
    size: int
    mtime_ms: int


@dataclasses.dataclass
class Session:
    session_id: str
    source_harness: str
    title: str
    created_at: str
    updated_at: str
    cwd: str = ""
    model: Optional[str] = None
    model_provider: Optional[str] = None
    originator: Optional[str] = None
    cli_version: Optional[str] = None
    source_files: list[SourceFileInfo] = dataclasses.field(default_factory=list)
    messages: list[ChatMessage] = dataclasses.field(default_factory=list)
    notices: list[str] = dataclasses.field(default_factory=list)
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)


# Backwards-compatible alias
CodexSession = Session


def normalize_iso_timestamp(ts: Any) -> str:
    """Normalize epoch seconds/ms/ns or datetime strings to ISO-8601 UTC."""
    if ts is None or ts == "":
        return ""
    if isinstance(ts, (int, float)):
        val = float(ts)
        if val > 1e16:  # nanoseconds
            val /= 1e9
        elif val > 1e11:  # milliseconds
            val /= 1e3
        return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    s = str(ts).strip()
    if not s:
        return ""
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return normalize_iso_timestamp(float(s))
    # Handle SQLite datetime like "2026-12-22 13:44:02.531448+00:00"
    try:
        iso_candidate = s.replace(" ", "T", 1) if " " in s and "T" not in s else s
        if iso_candidate.endswith("Z"):
            iso_candidate = iso_candidate[:-1] + "+00:00"
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    except Exception:
        return s


def _unwrap_heartbeat(match: re.Match[str]) -> str:
    inner = match.group(1)
    inst = HEARTBEAT_INSTRUCTIONS_RE.search(inner)
    if inst:
        return inst.group(1).strip()
    msg = HEARTBEAT_MESSAGE_RE.search(inner)
    if msg:
        text = msg.group(1).strip()
        if text:
            return text
    dec = HEARTBEAT_DECISION_RE.search(inner)
    if dec and dec.group(1).strip():
        return f"[Heartbeat: {dec.group(1).strip()}]"
    return inner.strip()


def strip_harness_boilerplate(text: str, harness: Optional[str] = None) -> str:
    """Remove harness XML/system wrappers from user and assistant messages."""
    cleaned = text.strip()
    cleaned = AGENTS_MD_PREFIX_RE.sub("", cleaned).strip()
    for pat in BOILERPLATE_TAG_PATTERNS:
        cleaned = pat.sub("", cleaned)

    if "<heartbeat>" in cleaned:
        cleaned = HEARTBEAT_BLOCK_RE.sub(_unwrap_heartbeat, cleaned)

    # For Antigravity/T3 context handoffs, keep only the final `User message:` if wrapped in Context handoff
    if (harness in ("antigravity", "t3", None)) and "Context handoff (full_thread_summary):" in cleaned:
        marker = "\nUser message:\n"
        if marker in cleaned:
            cleaned = cleaned.split(marker, 1)[1].strip()

    cleaned = USER_REQUEST_WRAPPER_RE.sub("", cleaned)
    cleaned = USER_REQUEST_LOWER_RE.sub("", cleaned)
    cleaned = USER_QUERY_WRAPPER_RE.sub("", cleaned)
    cleaned = QUESTION_REPLY_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


# Backwards-compatible alias
strip_codex_boilerplate = strip_harness_boilerplate


def derive_title(messages: list[ChatMessage], fallback: str) -> str:
    skip_headings = {
        "# files mentioned by the user:",
        "## referenced chats with codex:",
        "## my request for codex:",
    }
    for msg in messages:
        if msg.role != "user":
            continue
        candidate = strip_harness_boilerplate(msg.text or msg.raw_text)
        if not candidate:
            continue
        for line in candidate.splitlines():
            line = line.strip()
            if not line or line.startswith("<") or line.startswith("# AGENTS.md"):
                continue
            if line.lower() in skip_headings:
                continue
            line = re.sub(r"\s+", " ", line)
            return line[:80] + ("..." if len(line) > 80 else "")
    return fallback
