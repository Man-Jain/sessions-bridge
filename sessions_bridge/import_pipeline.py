from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .adapters.base import ImportOptions, deterministic_uuid, trim_messages
from .model import ChatMessage, Session, derive_title, normalize_iso_timestamp, strip_harness_boilerplate


DEFAULT_T3_MANIFEST = Path.home() / ".t3" / "userdata" / "model-manifest.json"
DEFAULT_OPENCODE_DATA = Path.home() / ".local" / "share" / "opencode"
DEFAULT_OPENCODE_CONFIG = Path.home() / ".config" / "opencode"

_OPENCODE_ENV_PROVIDER_MAP = {
    "OPENAI_API_KEY": "openai",
    "ANTHROPIC_API_KEY": "anthropic",
    "GEMINI_API_KEY": "google",
    "GOOGLE_GENERATIVE_AI_API_KEY": "google",
    "OPENROUTER_API_KEY": "openrouter",
    "DEEPSEEK_API_KEY": "deepseek",
    "XAI_API_KEY": "xai",
    "GROQ_API_KEY": "groq",
    "MISTRAL_API_KEY": "mistral",
}

_T3_INTERNAL_MODEL_PREFIXES = (
    "gemini-4-",
    "gemini-3.8-",
    "gemini-3.7-",
    "gemini-3.6-",
    "gemini-pro-agent",
    "gpt-6-",
    "gpt-6.",
    "gpt-5.6-",
    "gpt-daybreak-",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-5",
    "claude-fable-",
)

_STATIC_T3_MODELS: dict[str, tuple[str, set[str]]] = {
    "codex": (
        "gpt-6.3-astra",
        {
            "gpt-6.3-astra",
            "gpt-6.2-sol",
            "gpt-6.1-terra",
            "gpt-6-luna",
            "gpt-6.2-astra",
            "gpt-6.1-sol",
            "gpt-6-astra",
            "gpt-6-sol",
            "gpt-5.6-sol",
            "gpt-5.6-terra",
            "gpt-5.6-luna",
            "gpt-5.5",
            "gpt-5.4-mini",
            "gpt-5.3-codex-spark",
            "gpt-daybreak-blue-latest",
            "gpt-daybreak-red-latest",
        },
    ),
    "claudeAgent": (
        "claude-opus-5-6",
        {
            "claude-opus-5-6",
            "claude-sonnet-5-6",
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "claude-fable-5-2",
            "claude-fable-5-1",
            "claude-fable-5",
            "claude-opus-5",
            "claude-opus-4-8",
            "claude-opus-4-7",
            "claude-opus-4-6",
            "claude-opus-4-5",
            "claude-sonnet-5",
            "claude-sonnet-4-6",
            "claude-haiku-5-5",
            "claude-haiku-4-5",
        },
    ),
    "antigravity": (
        "gemini-3.8-flash-high",
        {
            "gemini-4-carbon",
            "gemini-4-argon",
            "gemini-4-hydrogen",
            "gemini-4-neon",
            "gemini-3.8-flash",
            "gemini-3.8-flash-high",
            "gemini-3.8-flash-medium",
            "gemini-3.8-flash-low",
            "gemini-3.7-flash-high",
            "gemini-3.7-flash-medium",
            "gemini-3.7-flash-low",
            "gemini-3.6-flash-high",
            "gemini-3.6-flash-medium",
            "gemini-3.6-flash-low",
            "gemini-pro-agent",
            "gemini-3.1-pro-low",
        },
    ),
}


@dataclasses.dataclass
class PreparedSession:
    source: Session
    source_harness: str
    session_id: str
    target_harness: str
    target_id: str
    title: str
    cwd: str
    created_at: str
    updated_at: str
    messages: list[ChatMessage]
    dropped_count: int
    target_driver: str
    target_model: str
    target_provider_id: Optional[str] = None
    warnings: list[str] = dataclasses.field(default_factory=list)


def _parse_iso_dt(value: Optional[str], fallback: datetime) -> datetime:
    norm = normalize_iso_timestamp(value)
    if norm:
        try:
            iso = norm[:-1] + "+00:00" if norm.endswith("Z") else norm
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass
    return fallback


def _fmt_iso_ms(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def load_t3_model_catalog(manifest_path: Optional[Path] = None) -> dict[str, tuple[str, set[str]]]:
    catalog = {k: (d, set(s)) for k, (d, s) in _STATIC_T3_MODELS.items()}
    path = manifest_path or DEFAULT_T3_MANIFEST
    if not path.exists():
        return catalog
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        manifest = raw.get("manifest") if isinstance(raw, dict) else None
        providers = manifest.get("providers") if isinstance(manifest, dict) else None
        if not isinstance(providers, dict):
            return catalog
        for driver, info in providers.items():
            if not isinstance(info, dict):
                continue
            default_slug = str((info.get("defaults") or {}).get("chat") or "").strip()
            slugs = {
                str(m["slug"]).strip()
                for m in (info.get("models") or [])
                if isinstance(m, dict) and m.get("slug")
            }
            if driver in catalog:
                prev_def, prev_slugs = catalog[driver]
                catalog[driver] = (default_slug or prev_def, prev_slugs | slugs)
            elif default_slug or slugs:
                fallback = default_slug or next(iter(sorted(slugs)), "")
                if fallback:
                    catalog[driver] = (fallback, slugs)
    except Exception:
        pass
    return catalog


def resolve_t3_provider_and_model(
    session: Session,
    options: ImportOptions,
    *,
    catalog: Optional[dict[str, tuple[str, set[str]]]] = None,
) -> tuple[str, str, str]:
    cat = catalog if catalog is not None else load_t3_model_catalog()
    explicit_prov = (options.t3_provider or "").strip()
    if explicit_prov:
        driver = explicit_prov
    elif session.source_harness == "antigravity":
        driver = "antigravity"
    elif session.source_harness == "claude":
        driver = "claudeAgent"
    else:
        driver = "codex"
    provider_inst = driver

    default_slug, allowed_slugs = cat.get(driver, ("gpt-6.3-astra", {"gpt-6.3-astra"}))
    raw_model = (options.model or session.model or "").strip()

    # Honor explicit user override unless empty; map incompatible source slugs cleanly
    if options.model and options.model.strip():
        chosen = options.model.strip()
        if chosen in allowed_slugs:
            return driver, provider_inst, chosen
        # Normalize common Claude/Gemini aliases cleanly when explicitly supplied
        if driver == "claudeAgent" and chosen.startswith("claude-"):
            return driver, provider_inst, chosen
        if driver == "antigravity" and chosen.startswith("gemini-"):
            return driver, provider_inst, chosen
        return driver, provider_inst, chosen if driver not in cat else default_slug

    if raw_model and raw_model in allowed_slugs:
        return driver, provider_inst, raw_model

    low = raw_model.lower()
    if driver == "codex":
        if "spark" in low:
            return driver, provider_inst, "gpt-5.3-codex-spark"
        if "mini" in low and "gpt-5.4-mini" in allowed_slugs:
            return driver, provider_inst, "gpt-5.4-mini"
        return driver, provider_inst, default_slug

    if driver == "claudeAgent":
        if "sonnet" in low:
            return driver, provider_inst, "claude-sonnet-5-6" if "claude-sonnet-5-6" in allowed_slugs else default_slug
        if "haiku" in low:
            return driver, provider_inst, "claude-haiku-5-5" if "claude-haiku-5-5" in allowed_slugs else default_slug
        return driver, provider_inst, default_slug

    if driver == "antigravity":
        if "flash" in low:
            return driver, provider_inst, "gemini-3.8-flash-high" if "gemini-3.8-flash-high" in allowed_slugs else default_slug
        if "carbon" in low and "gemini-4-carbon" in allowed_slugs:
            return driver, provider_inst, "gemini-4-carbon"
        if "argon" in low and "gemini-4-argon" in allowed_slugs:
            return driver, provider_inst, "gemini-4-argon"
        return driver, provider_inst, default_slug

    return driver, provider_inst, raw_model or default_slug


def load_opencode_provider_info(
    data_dir: Optional[Path] = None,
    config_dir: Optional[Path] = None,
) -> tuple[set[str], tuple[str, str]]:
    connected: set[str] = {"opencode"}
    default_pair: tuple[str, str] = ("opencode", "big-pickle")

    d_root = data_dir or DEFAULT_OPENCODE_DATA
    c_root = config_dir or DEFAULT_OPENCODE_CONFIG

    auth_file = d_root / "auth.json"
    if auth_file.exists():
        try:
            raw_auth = json.loads(auth_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw_auth, dict):
                for key, val in raw_auth.items():
                    if key and val:
                        connected.add(str(key).strip().lower())
        except Exception:
            pass

    for cfg_name in ("opencode.json", "config.json"):
        cfg_file = c_root / cfg_name
        if not cfg_file.exists():
            continue
        try:
            raw_cfg = json.loads(cfg_file.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(raw_cfg, dict):
                continue
            provs = raw_cfg.get("provider")
            if isinstance(provs, dict):
                for pk in provs:
                    if pk:
                        connected.add(str(pk).strip().lower())
            model_spec = raw_cfg.get("model")
            if isinstance(model_spec, str) and "/" in model_spec:
                p_id, m_id = model_spec.split("/", 1)
                p_clean = p_id.strip().lower()
                m_clean = m_id.strip()
                if p_clean and m_clean:
                    default_pair = (p_clean, m_clean)
        except Exception:
            pass

    for env_key, prov in _OPENCODE_ENV_PROVIDER_MAP.items():
        if os.environ.get(env_key):
            connected.add(prov)

    return connected, default_pair


def _is_opencode_incompatible_model_slug(raw_model: str) -> bool:
    low = (raw_model or "").strip().lower()
    if not low or low == "default":
        return True
    return any(low.startswith(pref) for pref in _T3_INTERNAL_MODEL_PREFIXES)


def resolve_opencode_provider_and_model(
    session: Session,
    options: ImportOptions,
    *,
    connected_providers: Optional[set[str]] = None,
    default_pair: Optional[tuple[str, str]] = None,
) -> tuple[str, str]:
    if connected_providers is None or default_pair is None:
        loaded_conn, loaded_def = load_opencode_provider_info()
        if connected_providers is None:
            connected_providers = loaded_conn
        if default_pair is None:
            default_pair = loaded_def

    explicit = (options.model or "").strip()
    if explicit and explicit.lower() != "default":
        if "/" in explicit:
            prov, mod = explicit.split("/", 1)
            return prov.strip().lower() or "opencode", mod.strip() or default_pair[1]
        low = explicit.lower()
        if low.startswith(("gpt-", "o1", "o3", "o4")):
            return "openai", explicit
        if low.startswith("claude-"):
            return "anthropic", explicit
        if low.startswith("gemini-"):
            return "google", explicit
        return "opencode", explicit

    raw_model = (session.model or "").strip()
    raw_prov = (session.model_provider or "").strip().lower()
    if raw_prov in ("claudeagent", "claude"):
        mapped_prov = "anthropic"
    elif raw_prov == "codex":
        mapped_prov = "openai"
    elif raw_prov == "antigravity":
        mapped_prov = ""
    elif raw_prov:
        mapped_prov = raw_prov
    else:
        low_m = raw_model.lower()
        if low_m.startswith(("gpt-", "o1", "o3", "o4")):
            mapped_prov = "openai"
        elif low_m.startswith("claude-"):
            mapped_prov = "anthropic"
        elif low_m.startswith("gemini-"):
            mapped_prov = "google"
        elif low_m == "big-pickle":
            mapped_prov = "opencode"
        else:
            mapped_prov = ""

    if raw_model and not _is_opencode_incompatible_model_slug(raw_model):
        if mapped_prov and mapped_prov in connected_providers:
            return mapped_prov, raw_model
        if raw_model == "big-pickle":
            return "opencode", "big-pickle"

    return default_pair


def resolve_target_model(target_harness: str, session: Session, options: ImportOptions) -> str:
    raw = (options.model or session.model or "").strip()
    low = raw.lower()
    if target_harness == "t3":
        _, _, m = resolve_t3_provider_and_model(session, options)
        return m
    if target_harness == "codex":
        if options.model and options.model.strip():
            return options.model.strip()
        if raw and (low.startswith("gpt-") or low.startswith("o1") or low.startswith("o3") or low.startswith("o4") or "codex" in low):
            return raw
        return "gpt-5.4"
    if target_harness == "claude":
        if options.model and options.model.strip():
            return options.model.strip()
        if raw and low.startswith("claude-"):
            return raw
        return "claude-sonnet-4-5"
    if target_harness == "antigravity":
        if options.model and options.model.strip():
            return options.model.strip()
        if raw and ("gemini" in low or low in ("flash", "pro")):
            return raw
        return "gemini-3.8-flash" if options.mode == "local" else "Gemini 3.8 Flash"
    if target_harness == "opencode":
        _, m = resolve_opencode_provider_and_model(session, options)
        return m
    return raw or ""


def compute_target_id(target_harness: str, session: Session) -> str:
    if target_harness == "t3":
        if session.source_harness == "t3":
            return session.session_id
        return f"import:{session.source_harness}:{session.session_id}"
    if target_harness == "antigravity":
        if session.source_harness == "antigravity":
            return deterministic_uuid("antigravity", session.session_id)
        return deterministic_uuid("antigravity", f"{session.source_harness}:{session.session_id}")
    if target_harness == "opencode":
        uid = deterministic_uuid(f"opencode:{session.source_harness}", session.session_id)
        return f"ses_{uid.replace('-', '')[:24]}"
    return deterministic_uuid(f"{target_harness}:{session.source_harness}", session.session_id)


def normalize_session_cwd(raw_cwd: Optional[str]) -> str:
    raw = (raw_cwd or "").strip()
    if raw:
        try:
            expanded = os.path.expanduser(raw)
            return os.path.normpath(expanded)
        except Exception:
            return raw
    return str(Path.home())


def is_non_project_cwd(raw_cwd: Optional[str]) -> bool:
    """Return True when cwd is empty, filesystem root, $HOME, or a harness scratch directory."""
    raw = (raw_cwd or "").strip()
    if not raw:
        return True
    norm = os.path.normpath(os.path.expanduser(raw))
    home = os.path.normpath(str(Path.home()))
    if norm in ("", ".", "/", home):
        return True
    scratch_prefixes = (
        os.path.normpath(os.path.join(home, ".t3", "scratch")),
        os.path.normpath(os.path.join(home, "Library", "Application Support", "Claude", "scratch-workspaces")),
    )
    for pref in scratch_prefixes:
        if norm == pref or norm.startswith(pref + "/"):
            return True
    return False


def is_path_within_workspace(cwd: Optional[str], workspace_root: Optional[str]) -> bool:
    """Return True when cwd equals workspace_root or is inside it."""
    if not cwd or not workspace_root:
        return False
    norm_cwd = os.path.normpath(os.path.expanduser(cwd))
    norm_root = os.path.normpath(os.path.expanduser(workspace_root))
    if norm_root == "/":
        return False
    if norm_cwd == norm_root or norm_cwd.startswith(norm_root.rstrip("/") + "/"):
        return True
    try:
        real_cwd = os.path.realpath(norm_cwd)
        real_root = os.path.realpath(norm_root)
        return real_cwd == real_root or real_cwd.startswith(real_root.rstrip("/") + "/")
    except Exception:
        return False


def resolve_project_workspace_root(raw_cwd: Optional[str]) -> str:
    """Resolve a session cwd to its main git repo root (handling linked worktrees) or normalized dir."""
    norm = normalize_session_cwd(raw_cwd)
    if is_non_project_cwd(norm) or not os.path.isdir(norm):
        return norm

    home = os.path.normpath(str(Path.home()))
    try:
        proc = subprocess.run(
            ["git", "-C", norm, "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=2.5,
        )
        if proc.returncode == 0:
            first_wt: Optional[str] = None
            for line in proc.stdout.splitlines():
                if line.startswith("worktree "):
                    first_wt = line[len("worktree ") :].strip()
                    break
            if first_wt:
                norm_wt = os.path.normpath(first_wt)
                if not is_non_project_cwd(norm_wt) and os.path.isdir(norm_wt):
                    # Preserve non-worktree symlink spelling when norm itself equals norm_wt via realpath
                    if os.path.realpath(norm) == os.path.realpath(norm_wt):
                        return norm
                    return norm_wt
    except Exception:
        pass

    # Fallback: walk upward for a .git directory (ignoring $HOME)
    cur = Path(norm)
    while cur != cur.parent and os.path.normpath(str(cur)) != home:
        if (cur / ".git").exists():
            return os.path.normpath(str(cur))
        cur = cur.parent
    return norm


def normalize_chat_messages(
    session: Session,
    options: ImportOptions,
    *,
    allow_empty_fallback: bool = False,
) -> tuple[list[ChatMessage], int, datetime, datetime]:
    kept_raw, dropped = trim_messages(session.messages, options.max_messages)
    cleaned: list[ChatMessage] = []
    for m in kept_raw:
        role = "user" if m.role == "user" else "assistant"
        text = strip_harness_boilerplate(m.text or m.raw_text or "", session.source_harness)
        if not text:
            if m.tools:
                text = "(tool activity)"
            elif m.reasoning:
                text = "(reasoning step)"
            else:
                continue
        cleaned.append(
            ChatMessage(
                role=role,
                text=text,
                raw_text=m.raw_text or text,
                timestamp=normalize_iso_timestamp(m.timestamp),
                phase=m.phase,
                model=m.model,
                tools=list(m.tools or []),
                reasoning=list(m.reasoning or []),
                images=list(m.images or []),
            )
        )

    if not cleaned and allow_empty_fallback:
        fallback_ts = normalize_iso_timestamp(session.created_at or session.updated_at) or _fmt_iso_ms(
            datetime.now(timezone.utc)
        )
        cleaned.append(
            ChatMessage(
                role="user",
                text="(imported empty session)",
                raw_text="(imported empty session)",
                timestamp=fallback_ts,
            )
        )

    now_dt = datetime.now(timezone.utc)
    created_dt = _parse_iso_dt(session.created_at or (cleaned[0].timestamp if cleaned else ""), now_dt)
    cursor_dt = created_dt
    for idx, m in enumerate(cleaned):
        mdt = _parse_iso_dt(m.timestamp, cursor_dt if idx == 0 else cursor_dt + timedelta(milliseconds=100))
        if idx > 0 and mdt <= cursor_dt:
            mdt = cursor_dt + timedelta(milliseconds=1)
        elif idx == 0 and mdt < created_dt:
            mdt = created_dt
        m.timestamp = _fmt_iso_ms(mdt)
        cursor_dt = mdt

    updated_dt = _parse_iso_dt(session.updated_at, cursor_dt)
    if updated_dt < cursor_dt:
        updated_dt = cursor_dt

    return cleaned, dropped, created_dt, updated_dt


def prepare_session_for_target(
    session: Session,
    target_harness: str,
    options: ImportOptions,
    *,
    allow_empty_fallback: bool = False,
    t3_catalog: Optional[dict[str, tuple[str, set[str]]]] = None,
    opencode_info: Optional[tuple[set[str], tuple[str, str]]] = None,
) -> Optional[PreparedSession]:
    messages, dropped, created_dt, updated_dt = normalize_chat_messages(
        session,
        options,
        allow_empty_fallback=allow_empty_fallback,
    )
    if not messages:
        return None

    clean_title = re.sub(r"\s+", " ", (session.title or "").strip())
    if not clean_title:
        clean_title = derive_title(messages, f"Imported {session.source_harness} {session.session_id[:8]}")

    cwd = normalize_session_cwd(session.cwd)
    target_id = compute_target_id(target_harness, session)

    if target_harness == "t3":
        driver, provider_inst, target_model = resolve_t3_provider_and_model(
            session, options, catalog=t3_catalog
        )
    elif target_harness == "opencode":
        conn_provs, def_pair = opencode_info if opencode_info is not None else load_opencode_provider_info()
        provider_inst, target_model = resolve_opencode_provider_and_model(
            session, options, connected_providers=conn_provs, default_pair=def_pair
        )
        driver = "opencode"
    else:
        driver = target_harness
        provider_inst = session.model_provider
        target_model = resolve_target_model(target_harness, session, options)

    return PreparedSession(
        source=session,
        source_harness=session.source_harness,
        session_id=session.session_id,
        target_harness=target_harness,
        target_id=target_id,
        title=clean_title,
        cwd=cwd,
        created_at=_fmt_iso_ms(created_dt),
        updated_at=_fmt_iso_ms(updated_dt),
        messages=messages,
        dropped_count=dropped,
        target_driver=driver,
        target_model=target_model,
        target_provider_id=provider_inst,
    )


def prepare_sessions_for_target(
    sessions: list[Session],
    target_harness: str,
    options: ImportOptions,
    *,
    allow_empty_fallback: bool = False,
) -> list[PreparedSession]:
    t3_catalog = load_t3_model_catalog() if target_harness == "t3" else None
    opencode_info = load_opencode_provider_info() if target_harness == "opencode" else None
    out: list[PreparedSession] = []
    for s in sessions:
        prep = prepare_session_for_target(
            s,
            target_harness,
            options,
            allow_empty_fallback=allow_empty_fallback,
            t3_catalog=t3_catalog,
            opencode_info=opencode_info,
        )
        if prep is not None:
            out.append(prep)
    return out


def backup_file(path: Path) -> Optional[Path]:
    if not path.exists():
        return None
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bak = path.parent / f"{path.name}.bak-{ts}"
    shutil.copy2(path, bak)
    return bak


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def remove_path(
    path: Path,
    *,
    permanent: bool = False,
    trash_dir: Optional[Path] = None,
) -> tuple[bool, str]:
    """Remove a file or directory, moving to macOS Trash by default unless permanent=True.

    Returns (removed, mode) where mode is 'trashed', 'deleted', or ''.
    """
    if not path.exists() and not path.is_symlink():
        return False, ""

    use_trash = (not permanent) and (trash_dir is not None or sys.platform == "darwin")
    if use_trash:
        target_trash = trash_dir if trash_dir is not None else (Path.home() / ".Trash")
        target_trash.mkdir(parents=True, exist_ok=True)
        dest = target_trash / path.name
        if dest.exists() or dest.is_symlink():
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            stem = path.stem if not path.is_dir() else path.name
            suffix = path.suffix if not path.is_dir() else ""
            counter = 1
            while True:
                cand_name = f"{stem}_{ts}_{counter}{suffix}"
                dest = target_trash / cand_name
                if not dest.exists() and not dest.is_symlink():
                    break
                counter += 1
        shutil.move(str(path), str(dest))
        return True, "trashed"

    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)
    return True, "deleted"


def is_app_process_running(patterns: tuple[str, ...]) -> bool:
    for pat in patterns:
        try:
            proc = subprocess.run(
                ["pgrep", "-f", pat],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return True
        except Exception:
            pass
    return False
