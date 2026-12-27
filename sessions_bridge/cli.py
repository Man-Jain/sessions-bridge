from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from .adapters import detect_all_harnesses, get_adapter, list_adapters
from .adapters.base import DeleteOptions, DeleteResult, ImportOptions, LoadOptions, filter_sessions
from .exporters import export_sessions, parse_exported_chat, render_json, render_markdown
from .model import Session


def _resolve_from_harnesses(spec: str) -> list[str]:
    raw = [part.strip().lower() for part in spec.split(",") if part.strip()]
    if not raw or "all" in raw:
        return [st.name for st in detect_all_harnesses() if st.installed and st.can_read]
    seen: set[str] = set()
    names: list[str] = []
    for item in raw:
        adapter = get_adapter(item)
        if adapter.name not in seen:
            seen.add(adapter.name)
            names.append(adapter.name)
    return names


def _load_sessions_from_args(args: argparse.Namespace, *, default_from: str = "all") -> list[Session]:
    from_exports: Optional[str] = getattr(args, "from_exports", None)
    raw_ids = getattr(args, "session_ids", None) or []
    load_opts = LoadOptions(
        source=Path(args.source).expanduser() if getattr(args, "source", None) else None,
        session_filter=getattr(args, "session", None),
        session_ids=set(raw_ids) if raw_ids else None,
        cwd_filter=getattr(args, "cwd", None),
        since_filter=getattr(args, "since", None),
        limit=getattr(args, "limit", None),
        include_tools=getattr(args, "include_tools", False),
        include_reasoning=getattr(args, "include_reasoning", False),
        include_developer=getattr(args, "include_developer", False),
        include_compacted=getattr(args, "include_compacted", False),
        include_subagents=getattr(args, "include_subagents", False),
        keep_boilerplate=getattr(args, "keep_boilerplate", False),
    )

    if from_exports:
        target = Path(from_exports).expanduser()
        if target.is_file():
            files = [target]
        else:
            # Prefer .json > .md > .txt when multiple formats share the same stem
            ext_rank = {".json": 0, ".md": 1, ".txt": 2}
            by_stem: dict[tuple[Path, str], Path] = {}
            for p in sorted(target.rglob("*")):
                if (
                    p.is_file()
                    and p.suffix in ext_rank
                    and p.name not in ("INDEX.md", "manifest.json")
                ):
                    key = (p.parent, p.stem)
                    prev = by_stem.get(key)
                    if prev is None or ext_rank[p.suffix] < ext_rank[prev.suffix]:
                        by_stem[key] = p
            files = sorted(by_stem.values())
        sessions = [parse_exported_chat(p) for p in files]
        return filter_sessions(sessions, load_opts)

    from_spec = getattr(args, "from_harness", None) or default_from
    harness_names = _resolve_from_harnesses(from_spec)
    if load_opts.source is not None and len(harness_names) != 1:
        raise ValueError("--source can only be used when --from specifies a single harness.")

    all_sessions: list[Session] = []
    for hname in harness_names:
        adapter = get_adapter(hname)
        all_sessions.extend(adapter.load_sessions(load_opts))

    return filter_sessions(all_sessions, load_opts)


def _add_source_filter_args(
    p: argparse.ArgumentParser,
    *,
    default_from: str = "all",
    allow_exports: bool = False,
) -> None:
    p.add_argument(
        "--from",
        dest="from_harness",
        default=default_from,
        help=(
            f"Source harness(es), comma-separated or 'all' (default: {default_from}). "
            "Supported: " + ", ".join(a.name for a in list_adapters())
        ),
    )
    p.add_argument(
        "--source",
        default=None,
        help="Optional explicit source directory or file (when --from is a single harness)",
    )
    if allow_exports:
        p.add_argument(
            "--from-exports",
            default=None,
            help="Load sessions from previously exported .md / .txt / .json file or directory",
        )
    p.add_argument("--session", default=None, help="Filter by session ID or title substring")
    p.add_argument(
        "--session-id",
        dest="session_ids",
        action="append",
        default=None,
        help="Filter by exact session ID (repeatable)",
    )
    p.add_argument("--cwd", default=None, help="Filter by workspace cwd substring")
    p.add_argument("--since", default=None, help="Only sessions updated at/after ISO prefix (e.g. 2026-11-01)")
    p.add_argument("--limit", type=int, default=None, help="Maximum number of sessions (newest first)")
    p.add_argument("--include-tools", action="store_true", help="Include tool calls and outputs")
    p.add_argument("--include-reasoning", action="store_true", help="Include reasoning/thinking summaries")
    p.add_argument("--include-developer", action="store_true", help="Include developer/system messages")
    p.add_argument("--include-compacted", action="store_true", help="Include context compaction notices")
    p.add_argument("--include-subagents", action="store_true", help="Include subagent / sidechain sessions")
    p.add_argument("--keep-boilerplate", action="store_true", help="Keep harness XML/system prompt wrappers")


def _add_import_target_args(p: argparse.ArgumentParser, *, require_to: bool) -> None:
    if require_to:
        p.add_argument(
            "--to",
            dest="to_harness",
            required=True,
            help="Target harness: " + ", ".join(a.name for a in list_adapters() if a.can_write),
        )
    p.add_argument("--target", default=None, help="Optional explicit target path / DB / directory")
    p.add_argument("--db", default=None, help="Alias for --target (e.g., T3 statev2.sqlite path)")
    p.add_argument("--bundle-dir", default=None, help="Alias for --target (Antigravity --mode bundle dir)")
    p.add_argument("--overwrite", action="store_true", help="Overwrite existing imported sessions")
    p.add_argument("--no-backup", action="store_true", help="Skip automatic SQLite backup before writing")
    p.add_argument("--max-messages", type=int, default=200, help="Max messages per session (0 = unlimited, default: 200)")
    p.add_argument("--project-id", default=None, help="Explicit target project ID (T3 / Antigravity)")
    p.add_argument("--model", default=None, help="Target model override")
    p.add_argument("--mode", default=None, help="Target mode (Antigravity: local [default], cli, bundle, api)")
    p.add_argument("--t3-provider", default=None, help="Explicit T3 default_provider / providerInstanceId")
    p.add_argument("--empty", action="store_true", help="Create titled conversation without seed prompt (Antigravity api)")
    p.add_argument("--max-context-chars", type=int, default=24000, help="Max transcript chars for Antigravity seed prompt")
    p.add_argument("--dry-run", action="store_true", help="Preview without writing files or modifying databases")


def _run_import(args: argparse.Namespace, target_harness: str, default_from: str) -> int:
    sessions = _load_sessions_from_args(args, default_from=default_from)
    adapter = get_adapter(target_harness)
    if not adapter.can_write:
        raise ValueError(f"Target harness '{adapter.name}' does not support importing.")

    target_raw = args.target or args.db or args.bundle_dir
    max_msgs = None if args.max_messages <= 0 else args.max_messages
    imp_opts = ImportOptions(
        target=Path(target_raw).expanduser() if target_raw else None,
        overwrite=args.overwrite,
        dry_run=args.dry_run,
        backup=not args.no_backup,
        max_messages=max_msgs,
        project_id=args.project_id,
        model=args.model,
        mode=args.mode,
        t3_provider=args.t3_provider,
        empty=args.empty,
        max_context_chars=args.max_context_chars,
    )
    results = adapter.import_sessions(sessions, imp_opts)
    counts: dict[str, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "summary": counts,
                    "results": [
                        {
                            "target_harness": r.target_harness,
                            "source_harness": r.source_harness,
                            "session_id": r.session_id,
                            "target_id": r.target_id,
                            "title": r.title,
                            "status": r.status,
                            "message_count": r.message_count,
                            "detail": r.detail,
                            "error": r.error,
                        }
                        for r in results
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    for r in results:
        detail = r.error or r.detail or r.target_id
        print(
            f"[{r.status}:{r.source_harness}->{r.target_harness}] "
            f"{r.target_id or r.session_id} ({r.message_count} msgs) -> {detail} | {r.title}"
        )
    print(f"Summary: {counts}")
    return 0


def _run_delete(args: argparse.Namespace, default_from: str) -> int:
    has_selector = any(
        [
            getattr(args, "session", None),
            getattr(args, "session_ids", None),
            getattr(args, "cwd", None),
            getattr(args, "since", None),
            getattr(args, "limit", None) is not None,
            getattr(args, "source", None),
            getattr(args, "all_sessions", False),
        ]
    )
    if not args.dry_run and not has_selector:
        print(
            "Refusing to delete without a filter (--session, --session-id, --cwd, --since, --limit, or --all). "
            "Use --dry-run to preview.",
            file=sys.stderr,
        )
        return 2

    sessions = _load_sessions_from_args(args, default_from=default_from)
    if not sessions:
        if getattr(args, "json", False):
            print(json.dumps({"summary": {}, "results": []}, indent=2, ensure_ascii=False))
        else:
            print("No matching sessions found.")
        return 0

    if not args.dry_run and not args.yes:
        if getattr(args, "json", False) or not sys.stdin.isatty():
            print(
                "Refusing to delete without --yes in non-interactive mode (use --dry-run to preview).",
                file=sys.stderr,
            )
            return 2
        print(f"About to delete {len(sessions)} session(s):")
        for s in sessions[:10]:
            print(f"  [{s.source_harness:<11}] {s.session_id}  {s.title}")
        if len(sessions) > 10:
            print(f"  ... and {len(sessions) - 10} more")
        action_label = "permanently delete" if args.permanent else "delete (move files to Trash / remove DB rows)"
        try:
            ans = input(f"Proceed to {action_label} {len(sessions)} session(s)? [y/N]: ").strip().lower()
        except EOFError:
            ans = ""
        if ans not in ("y", "yes"):
            print("Aborted.")
            return 1

    target_path: Optional[Path] = None
    if args.target or args.db:
        target_path = Path(args.target or args.db).expanduser()
    elif args.source:
        src_p = Path(args.source).expanduser()
        if src_p.is_dir() or src_p.suffix in (".db", ".sqlite", ".sqlite3"):
            target_path = src_p
        elif src_p.is_file():
            resolved: Optional[Path] = None
            for parent in src_p.parents:
                if parent.name in ("brain", "sessions") and parent.parent.exists():
                    resolved = parent.parent
                    break
            target_path = resolved or src_p.parent

    del_opts = DeleteOptions(
        target=target_path,
        dry_run=args.dry_run,
        backup=not args.no_backup,
        permanent=args.permanent,
    )

    by_harness: dict[str, list[Session]] = {}
    for s in sessions:
        by_harness.setdefault(s.source_harness, []).append(s)

    results: list[DeleteResult] = []
    for hname, group in by_harness.items():
        adapter = get_adapter(hname)
        if not adapter.can_delete:
            for s in group:
                results.append(
                    DeleteResult(
                        harness=hname,
                        session_id=s.session_id,
                        title=s.title,
                        status="error",
                        error=f"Harness '{hname}' does not support deleting.",
                    )
                )
            continue
        results.extend(adapter.delete_sessions(group, del_opts))

    counts: dict[str, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
    exit_code = 1 if counts.get("error", 0) > 0 else 0

    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "summary": counts,
                    "results": [
                        {
                            "harness": r.harness,
                            "session_id": r.session_id,
                            "title": r.title,
                            "status": r.status,
                            "detail": r.detail,
                            "removed_paths": r.removed_paths,
                            "error": r.error,
                        }
                        for r in results
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return exit_code

    for r in results:
        detail = r.error or r.detail or r.session_id
        print(f"[{r.status}:{r.harness}] {r.session_id} -> {detail} | {r.title}")
    print(f"Summary: {counts}")
    return exit_code


def build_parser(*, default_from: str = "all") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sessions-bridge",
        description=(
            "Universal AI coding session exporter & cross-harness bridge "
            "(Codex, Claude Code, Antigravity/agy, T3 Code, Cursor, OpenCode)."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_harnesses = sub.add_parser("harnesses", aliases=["detect"], help="Detect installed harnesses and session counts")
    p_harnesses.add_argument("--json", action="store_true", help="Print JSON output")

    p_list = sub.add_parser("list", help="List sessions across one or all installed harnesses")
    _add_source_filter_args(p_list, default_from=default_from, allow_exports=True)
    p_list.add_argument("--json", action="store_true", help="Print JSON output")

    p_show = sub.add_parser("show", aliases=["inspect"], help="Inspect full messages of matching session(s)")
    _add_source_filter_args(p_show, default_from=default_from, allow_exports=True)
    p_show.add_argument("--json", action="store_true", help="Print JSON output")

    p_exp = sub.add_parser("export", help="Export sessions to Markdown / Plaintext / JSON")
    _add_source_filter_args(p_exp, default_from=default_from, allow_exports=True)
    p_exp.add_argument(
        "-o",
        "--output-dir",
        default="./exported_chats",
        help="Output directory for exported chats (default: ./exported_chats)",
    )
    p_exp.add_argument(
        "-f",
        "--format",
        choices=["md", "txt", "both", "json", "all"],
        default="both",
        help="Export format (default: both)",
    )
    p_exp.add_argument("--no-index", action="store_true", help="Do not write INDEX.md / manifest.json")
    p_exp.add_argument("--json", action="store_true", help="Print JSON output")

    p_imp = sub.add_parser("import", aliases=["migrate"], help="Import sessions from any harness or exports into any target harness")
    _add_source_filter_args(p_imp, default_from=default_from, allow_exports=True)
    _add_import_target_args(p_imp, require_to=True)
    p_imp.add_argument("--json", action="store_true", help="Print JSON output")

    p_t3 = sub.add_parser("import-t3", help="Shortcut for `import --to t3`")
    _add_source_filter_args(p_t3, default_from=default_from, allow_exports=True)
    _add_import_target_args(p_t3, require_to=False)
    p_t3.add_argument("--json", action="store_true", help="Print JSON output")

    p_agy = sub.add_parser("import-agy", help="Shortcut for `import --to antigravity`")
    _add_source_filter_args(p_agy, default_from=default_from, allow_exports=True)
    _add_import_target_args(p_agy, require_to=False)
    p_agy.add_argument("--json", action="store_true", help="Print JSON output")

    p_del = sub.add_parser("delete", aliases=["rm"], help="Delete sessions from one or all installed harnesses")
    _add_source_filter_args(p_del, default_from=default_from, allow_exports=False)
    p_del.add_argument("--target", default=None, help="Optional explicit target path / DB / directory")
    p_del.add_argument("--db", default=None, help="Alias for --target (e.g., T3 statev2.sqlite path)")
    p_del.add_argument("--all", dest="all_sessions", action="store_true", help="Allow deleting all matched sessions without a filter")
    p_del.add_argument("-y", "--yes", action="store_true", help="Confirm deletion without interactive prompt")
    p_del.add_argument("--dry-run", action="store_true", help="Preview without deleting files or modifying databases")
    p_del.add_argument("--permanent", action="store_true", help="Permanently remove files instead of moving to macOS Trash")
    p_del.add_argument("--no-backup", action="store_true", help="Skip automatic SQLite/index backups before deleting")
    p_del.add_argument("--json", action="store_true", help="Print JSON output")

    return parser


def main(argv: Optional[list[str]] = None, *, default_from: str = "all") -> int:
    parser = build_parser(default_from=default_from)
    args = parser.parse_args(argv)

    if args.command in ("harnesses", "detect"):
        statuses = detect_all_harnesses()
        if args.json:
            print(
                json.dumps(
                    [
                        {
                            "name": s.name,
                            "display_name": s.display_name,
                            "installed": s.installed,
                            "can_read": s.can_read,
                            "can_write": s.can_write,
                            "session_count": s.session_count,
                            "binary": s.binary,
                            "locations": s.locations,
                        }
                        for s in statuses
                    ],
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            print("Detected harnesses:")
            for s in statuses:
                state = "installed" if s.installed else "not installed"
                cnt = str(s.session_count) if s.session_count is not None else "-"
                rw = f"{'R' if s.can_read else '-'}{'W' if s.can_write else '-'}"
                locs = ", ".join(s.locations) if s.locations else (s.binary or "-")
                print(f"  {s.name:<12} [{state:<13}] [{rw}] sessions={cnt:<5}  {locs}")
        return 0

    if args.command == "list":
        sessions = _load_sessions_from_args(args, default_from=default_from)
        rows = [
            {
                "harness": s.source_harness,
                "session_id": s.session_id,
                "updated_at": s.updated_at,
                "created_at": s.created_at,
                "messages": len(s.messages),
                "cwd": s.cwd,
                "model": s.model,
                "title": s.title,
                "files": len(s.source_files),
            }
            for s in sessions
        ]
        if args.json:
            print(json.dumps(rows, indent=2, ensure_ascii=False))
        else:
            print(f"Found {len(rows)} session(s):")
            for r in rows:
                print(
                    f"  [{r['harness']:<11}] {r['updated_at'][:19]}  [{r['messages']:>4} msgs]  "
                    f"{r['session_id']}  {r['title']}  ({r['cwd']})"
                )
        return 0

    if args.command in ("show", "inspect"):
        sessions = _load_sessions_from_args(args, default_from=default_from)
        if args.json:
            payload = [json.loads(render_json(s)) for s in sessions]
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            for s in sessions:
                print(render_markdown(s))
        return 0

    if args.command == "export":
        sessions = _load_sessions_from_args(args, default_from=default_from)
        out_dir = Path(args.output_dir).expanduser()
        exported = export_sessions(
            sessions,
            out_dir,
            fmt=args.format,
            write_index=not args.no_index,
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "output_dir": str(out_dir),
                        "count": len(exported),
                        "exported": exported,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            print(f"Exported {len(exported)} session(s) to {out_dir}")
        return 0

    if args.command in ("import", "migrate"):
        return _run_import(args, args.to_harness, default_from)

    if args.command == "import-t3":
        return _run_import(args, "t3", default_from)

    if args.command == "import-agy":
        return _run_import(args, "antigravity", default_from)

    if args.command in ("delete", "rm"):
        return _run_delete(args, default_from)

    return 1


if __name__ == "__main__":
    sys.exit(main())
