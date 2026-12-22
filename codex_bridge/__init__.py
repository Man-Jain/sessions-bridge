from __future__ import annotations

"""Backwards-compatible shim re-exporting `sessions_bridge`."""

from sessions_bridge import *  # noqa: F401,F403
from sessions_bridge.adapters.antigravity import AntigravityAdapter, DEFAULT_AGY_BUNDLE_DIR
from sessions_bridge.adapters.base import ImportOptions, LoadOptions
from sessions_bridge.adapters.codex import (
    discover_codex_files as discover_session_files,
    parse_codex_files as _parse_codex_files,
)
from sessions_bridge.adapters.t3 import DEFAULT_T3_DB, T3Adapter, backup_sqlite_db


def parse_codex_files(files, **kwargs):
    return _parse_codex_files(files, **kwargs)


def import_sessions_to_t3(
    sessions,
    *,
    db_path=DEFAULT_T3_DB,
    project_id=None,
    overwrite=False,
    dry_run=False,
    backup=True,
    max_messages=200,
):
    return T3Adapter().import_sessions(
        list(sessions),
        ImportOptions(
            target=db_path,
            project_id=project_id,
            overwrite=overwrite,
            dry_run=dry_run,
            backup=backup,
            max_messages=max_messages,
        ),
    )


def import_sessions_to_agy(
    sessions,
    *,
    mode="bundle",
    bundle_dir=DEFAULT_AGY_BUNDLE_DIR,
    model="flash",
    project_id=None,
    empty=False,
    dry_run=False,
    max_context_chars=24000,
    **_extra,
):
    return AntigravityAdapter().import_sessions(
        list(sessions),
        ImportOptions(
            target=bundle_dir,
            mode=mode,
            model=model,
            project_id=project_id,
            empty=empty,
            dry_run=dry_run,
            max_context_chars=max_context_chars,
        ),
    )
