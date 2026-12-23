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


DEFAULT_OPENCODE_DATA_DIR = Path.home() / ".local" / "share" / "opencode"
DEFAULT_OPENCODE_CONFIG_DIR = Path.home() / ".config" / "opencode"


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
