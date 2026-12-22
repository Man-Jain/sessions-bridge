from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..model import (
    ChatMessage,
    Session,
    SourceFileInfo,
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


DEFAULT_GEMINI_TMP_DIR = Path.home() / ".gemini" / "tmp"
DEFAULT_OPENCODE_DATA_DIR = Path.home() / ".local" / "share" / "opencode"
DEFAULT_OPENCODE_CONFIG_DIR = Path.home() / ".config" / "opencode"


class GeminiCliAdapter(HarnessAdapter):
    name = "gemini-cli"
    aliases = ("gemini",)
    display_name = "Gemini CLI (~/.gemini/tmp)"
    can_read = True
    can_write = True

    def _discover_files(self, source: Path) -> list[Path]:
        if source.is_file():
            return [source]
        if not source.exists():
            return []
        return sorted(source.glob("*/chats/session-*.json"))

    def detect(self) -> HarnessStatus:
        binary = find_binary("gemini")
        files = self._discover_files(DEFAULT_GEMINI_TMP_DIR)
        installed = binary is not None or DEFAULT_GEMINI_TMP_DIR.exists()
        locs = [str(p) for p in (DEFAULT_GEMINI_TMP_DIR,) if p.exists()]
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
        source = options.source or DEFAULT_GEMINI_TMP_DIR
        files = self._discover_files(source)
        sessions: list[Session] = []
        for f in files:
            try:
                data = json.loads(f.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            sid = str(data.get("sessionId") or f.stem)
            created_at = normalize_iso_timestamp(data.get("startTime") or "")
            updated_at = normalize_iso_timestamp(data.get("lastUpdated") or created_at)
            messages: list[ChatMessage] = []
            model: Optional[str] = None
            for m in data.get("messages") or []:
                if not isinstance(m, dict):
                    continue
                mtype = str(m.get("type") or "")
                role = "user" if mtype == "user" else ("assistant" if mtype == "gemini" else "system")
                if role == "system" and not options.include_developer:
                    continue
                if m.get("model"):
                    model = str(m["model"])
                content = m.get("content")
                if isinstance(content, list):
                    raw_text = "\n".join(
                        b.get("text", "") if isinstance(b, dict) else str(b)
                        for b in content
                    ).strip()
                else:
                    raw_text = str(content or "").strip()
                text = raw_text if options.keep_boilerplate else strip_harness_boilerplate(raw_text, "gemini-cli")
                if not text:
                    continue
                messages.append(
                    ChatMessage(
                        role=role,
                        text=text,
                        raw_text=raw_text,
                        timestamp=normalize_iso_timestamp(m.get("timestamp") or ""),
                        model=model,
                    )
                )
            if not messages:
                continue
            st = f.stat()
            sessions.append(
                Session(
                    session_id=sid,
                    source_harness="gemini-cli",
                    title=derive_title(messages, f"Gemini {sid[:8]}"),
                    created_at=created_at or normalize_iso_timestamp(st.st_ctime),
                    updated_at=updated_at or normalize_iso_timestamp(st.st_mtime),
                    cwd=str(data.get("cwd") or ""),
                    model=model,
                    model_provider="google",
                    source_files=[SourceFileInfo(str(f), st.st_size, int(st.st_mtime * 1000))],
                    messages=messages,
                )
            )
        return filter_sessions(sessions, options)

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        tmp_dir = options.target or DEFAULT_GEMINI_TMP_DIR
        results: list[ImportResult] = []
        for s in sessions:
            target_sid = deterministic_uuid(f"gemini-cli:{s.source_harness}", s.session_id)
            kept, _ = trim_messages(s.messages, options.max_messages)
            if not kept:
                continue
            cwd = s.cwd or str(Path.home())
            proj_hash = hashlib.sha256(os.path.normpath(cwd).encode("utf-8")).hexdigest()
            created_at = normalize_iso_timestamp(s.created_at) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            updated_at = normalize_iso_timestamp(s.updated_at) or created_at
            ts_slug = created_at[:16].replace(":", "-")
            out_file = tmp_dir / proj_hash / "chats" / f"session-{ts_slug}-{target_sid[:8]}.json"

            exists = out_file.exists()
            if exists and not options.overwrite:
                results.append(
                    ImportResult(self.name, s.source_harness, s.session_id, target_sid, s.title, "skipped_existing", len(kept), str(out_file))
                )
                continue
            if options.dry_run:
                results.append(
                    ImportResult(self.name, s.source_harness, s.session_id, target_sid, s.title, "dry_run", len(kept), str(out_file))
                )
                continue

            out_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "sessionId": target_sid,
                "projectHash": proj_hash,
                "cwd": cwd,
                "startTime": created_at,
                "lastUpdated": updated_at,
                "messages": [
                    {
                        "id": f"msg-{idx}",
                        "timestamp": normalize_iso_timestamp(m.timestamp) or updated_at,
                        "type": "user" if m.role == "user" else "gemini",
                        "content": m.text,
                        "model": m.model or options.model or s.model or "gemini-2.5-pro",
                    }
                    for idx, m in enumerate(kept)
                ],
            }
            out_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            results.append(
                ImportResult(
                    self.name,
                    s.source_harness,
                    s.session_id,
                    target_sid,
                    s.title,
                    "overwritten" if exists else "imported",
                    len(kept),
                    str(out_file),
                )
            )
        return results


class OpenCodeAdapter(HarnessAdapter):
    name = "opencode"
    aliases = ()
    display_name = "OpenCode (~/.local/share/opencode)"
    can_read = True
    can_write = True

    def _storage_dir(self, base: Optional[Path] = None) -> Path:
        root = base or DEFAULT_OPENCODE_DATA_DIR
        return root / "storage" if (root / "storage").exists() or root == DEFAULT_OPENCODE_DATA_DIR else root

    def detect(self) -> HarnessStatus:
        binary = find_binary("opencode")
        sess_dir = self._storage_dir() / "session"
        count = len(list(sess_dir.rglob("ses_*.json"))) if sess_dir.exists() else 0
        installed = binary is not None or DEFAULT_OPENCODE_DATA_DIR.exists() or DEFAULT_OPENCODE_CONFIG_DIR.exists()
        locs = [str(p) for p in (DEFAULT_OPENCODE_DATA_DIR, DEFAULT_OPENCODE_CONFIG_DIR) if p.exists()]
        return HarnessStatus(
            name=self.name,
            display_name=self.display_name,
            installed=installed,
            can_read=True,
            can_write=True,
            session_count=count,
            locations=locs,
            binary=binary,
        )

    def load_sessions(self, options: LoadOptions) -> list[Session]:
        storage = self._storage_dir(options.source)
        sess_root = storage / "session"
        msg_root = storage / "message"
        part_root = storage / "part"
        if not sess_root.exists():
            return []

        sessions: list[Session] = []
        for sf in sorted(sess_root.rglob("*.json")):
            try:
                sdata = json.loads(sf.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            sid = str(sdata.get("id") or sf.stem)
            cwd = str(sdata.get("directory") or "")
            time_obj = sdata.get("time") or {}
            created_at = normalize_iso_timestamp(time_obj.get("created"))
            updated_at = normalize_iso_timestamp(time_obj.get("updated") or created_at)
            title = str(sdata.get("title") or "")

            messages: list[ChatMessage] = []
            s_msg_dir = msg_root / sid
            if s_msg_dir.exists():
                msg_files = sorted(s_msg_dir.glob("*.json"))
                for mf in msg_files:
                    try:
                        mdata = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
                    except Exception:
                        continue
                    mid = str(mdata.get("id") or mf.stem)
                    role = str(mdata.get("role") or "assistant")
                    mtime = (mdata.get("time") or {}).get("created")
                    parts_dir = part_root / mid
                    texts: list[str] = []
                    if parts_dir.exists():
                        for pf in sorted(parts_dir.glob("*.json")):
                            try:
                                pdata = json.loads(pf.read_text(encoding="utf-8", errors="replace"))
                            except Exception:
                                continue
                            if pdata.get("type") == "text" and pdata.get("text"):
                                texts.append(str(pdata["text"]))
                    raw_body = "\n".join(texts).strip()
                    body = raw_body if options.keep_boilerplate else strip_harness_boilerplate(raw_body, "opencode")
                    if body:
                        messages.append(
                            ChatMessage(
                                role=role,
                                text=body,
                                raw_text=raw_body,
                                timestamp=normalize_iso_timestamp(mtime),
                                model=mdata.get("modelID"),
                            )
                        )
            if not messages:
                continue
            st = sf.stat()
            sessions.append(
                Session(
                    session_id=sid,
                    source_harness="opencode",
                    title=title or derive_title(messages, f"OpenCode {sid[:8]}"),
                    created_at=created_at or normalize_iso_timestamp(st.st_ctime),
                    updated_at=updated_at or normalize_iso_timestamp(st.st_mtime),
                    cwd=cwd,
                    source_files=[SourceFileInfo(str(sf), st.st_size, int(st.st_mtime * 1000))],
                    messages=messages,
                )
            )
        return filter_sessions(sessions, options)

    def import_sessions(self, sessions: list[Session], options: ImportOptions) -> list[ImportResult]:
        storage = self._storage_dir(options.target)
        results: list[ImportResult] = []
        for s in sessions:
            target_uid = deterministic_uuid(f"opencode:{s.source_harness}", s.session_id)
            sid = f"ses_{target_uid.replace('-', '')[:24]}"
            kept, _ = trim_messages(s.messages, options.max_messages)
            if not kept:
                continue
            proj_id = hashlib.sha1((s.cwd or str(Path.home())).encode("utf-8")).hexdigest()[:16]
            sess_file = storage / "session" / proj_id / f"{sid}.json"
            exists = sess_file.exists()
            if exists and not options.overwrite:
                results.append(ImportResult(self.name, s.source_harness, s.session_id, sid, s.title, "skipped_existing", len(kept), str(sess_file)))
                continue
            if options.dry_run:
                results.append(ImportResult(self.name, s.source_harness, s.session_id, sid, s.title, "dry_run", len(kept), str(sess_file)))
                continue

            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            sess_file.parent.mkdir(parents=True, exist_ok=True)
            sess_file.write_text(
                json.dumps(
                    {
                        "id": sid,
                        "projectID": proj_id,
                        "directory": s.cwd or str(Path.home()),
                        "title": s.title,
                        "time": {"created": now_ms, "updated": now_ms},
                    },
                    indent=2,
                    ensure_ascii=False,
                ) + "\n",
                encoding="utf-8",
            )
            msg_dir = storage / "message" / sid
            msg_dir.mkdir(parents=True, exist_ok=True)
            for idx, m in enumerate(kept):
                mid = f"msg_{idx:06d}"
                (msg_dir / f"{mid}.json").write_text(
                    json.dumps(
                        {
                            "id": mid,
                            "sessionID": sid,
                            "role": m.role,
                            "time": {"created": now_ms + idx},
                            "modelID": m.model or options.model or s.model,
                        },
                        indent=2,
                        ensure_ascii=False,
                    ) + "\n",
                    encoding="utf-8",
                )
                part_dir = storage / "part" / mid
                part_dir.mkdir(parents=True, exist_ok=True)
                (part_dir / "prt_000001.json").write_text(
                    json.dumps(
                        {"id": "prt_000001", "sessionID": sid, "messageID": mid, "type": "text", "text": m.text},
                        indent=2,
                        ensure_ascii=False,
                    ) + "\n",
                    encoding="utf-8",
                )
            results.append(
                ImportResult(
                    self.name,
                    s.source_harness,
                    s.session_id,
                    sid,
                    s.title,
                    "overwritten" if exists else "imported",
                    len(kept),
                    str(sess_file),
                )
            )
        return results
