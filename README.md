<img src="macos/logo.png" width="112" alt="Sessions Bridge logo">

# Sessions Bridge (`sessions_bridge`)

**[Website and demo](https://man-jain.github.io/sessions-bridge/)** · **[Download for Mac](https://github.com/Man-Jain/sessions-bridge/releases/latest)**

A zero-dependency Python CLI and library to **detect**, **export** (Markdown, Plaintext, JSON), and **cross-import** AI coding agent chat sessions across installed agent harnesses.

## Supported Harnesses

| Harness | CLI ID (`--from` / `--to`) | Read / Export | Write / Import | Default Local Storage |
| --- | --- | --- | --- | --- |
| **Codex** | `codex` | `.jsonl` & `.jsonl.zst` + `session_index.jsonl` / `state_5.sqlite` | Rollout `.jsonl` + `session_index.jsonl` + `state_5.sqlite` | `~/.codex/sessions` |
| **Claude Code** | `claude` | `projects/*/*.jsonl` + `sessions-index.json` | `projects/<slug>/<uuid>.jsonl` + `sessions-index.json` | `~/.claude/projects` |
| **Antigravity (`agy`)** | `antigravity` (`agy`) | `brain/*/transcript.jsonl` + `conversation_summaries.db` | `--mode local` (native `conversations/*.db`, `annotations/*.pbtxt`, `conversation_summaries.db`, `agyhub_summaries_proto.pb`), `--mode cli` (`agy --app_data_dir antigravity`), `--mode bundle`, `--mode api` | `~/.gemini/antigravity` & `~/.t3/userdata/providers/antigravity/*/antigravity-acp` |
| **T3 Code** | `t3` | `statev2.sqlite` (`orchestration_v2_*`) | `statev2.sqlite` (`orchestration_v2_*` + `orchestration_events` + FTS5 + `v1_import` continuation + `.bak-*` backup) | `~/.t3/userdata/statev2.sqlite` |
| **Grok Build / Cursor** | `cursor` | `~/.grok/agent-host-daemon/sessions/*/session.sqlite` + `projects/*/agent-transcripts/*/*.jsonl` | `~/.grok/agent-host-daemon/sessions` (`session.sqlite` + `sidebar-state.json`) + `agent-transcripts` | `~/.grok/agent-host-daemon/sessions` & `~/.cursor/projects` |
| **OpenCode** | `opencode` | `opencode.db` (`session_v2`/`session_message`/`session_part` & v1) + `storage/` | `opencode.db` (`session_v2`, `worktree`, `session_message`, `session_part` + live HTTP API sync when running) + legacy `storage/` | `~/.local/share/opencode/opencode.db` |

## Requirements

- **Python 3.10+** (standard library only; no external Python packages required).
- For `.jsonl.zst` Codex archives on Python < 3.14 without `zstandard` installed, the `zstd` CLI (`brew install zstd`) is used automatically if present.

## Installation

Run directly from the repository without installing anything:

```bash
git clone https://github.com/Man-Jain/sessions-bridge.git
cd sessions-bridge
python3 sessions_bridge.py --help
```

Or install in editable mode to put `sessions-bridge` on your `PATH`:

```bash
pip install -e .
sessions-bridge harnesses
```

## macOS App (`SessionsBridge.app`)

Build the native SwiftUI macOS desktop app (no Xcode IDE required — only Apple Command Line Tools / `swiftc` and `iconutil`):

```bash
./macos/build_app.sh
open macos/build/SessionsBridge.app
# Optional: package a drag-and-drop DMG or install into Applications
./macos/build_dmg.sh 0.2.0
ditto macos/build/SessionsBridge.app /Applications/SessionsBridge.app
```

> **Note for Release DMG downloads:** Prebuilt `.dmg` releases are ad-hoc signed (not notarized with an Apple Developer ID). If macOS Gatekeeper warns when opening an app downloaded by a browser, drag `SessionsBridge.app` into `/Applications` and clear the download quarantine attribute:
>
> ```bash
> xattr -cr /Applications/SessionsBridge.app
> ```

The built `.app` (and downloadable `.dmg`) bundles both `sessions_bridge` and a standalone Python 3.14 runtime inside `Contents/Resources` so **no Python installation is required** to run the Mac app, and it provides:
- Sidebar listing all detected harnesses, with a bar showing how your sessions are spread across them (`Codex`, `Claude Code`, `Antigravity`, `T3 Code`, `Cursor / Grok Build`, `OpenCode`) + external exported folders.
- Session list grouped by date, with instant search, arrow-key navigation, and multi-select (click a badge, ⌘-click, ⇧-click, or Space).
- Transcript reader that folds each run of tool calls and reasoning into one line, renders Markdown (including tables), and has a rail on the right edge for jumping between your prompts.
- Export sheet, a Migrate sheet that previews what will change before writing anything, and a Delete confirmation sheet (with dry-run preview, macOS Trash support, automatic SQLite backups, and running-app warnings — quit Antigravity / T3 Code / OpenCode cleanly before modifying their stores).
- Migrate to several harnesses in one go, then send the same sessions on to any others with one click from the finished screen. The harness a session came from is left out of the destinations.
- Light and dark appearance (View > Appearance).

The logo and app icon are drawn in code by `macos/make_icon.swift`. To export a PNG at any size: `swift macos/make_icon.swift logo.png 1024`.

## Quick Start

### 1. Detect installed harnesses

```bash
python3 sessions_bridge.py harnesses
# JSON output:
python3 sessions_bridge.py harnesses --json
```

### 2. List sessions

```bash
# List the 20 newest sessions across all installed harnesses
python3 sessions_bridge.py list --limit 20

# Filter by harness(es), workspace, date, or session ID/title
python3 sessions_bridge.py list --from antigravity --limit 10
python3 sessions_bridge.py list --from codex,cursor,t3 --cwd my-repo --since 2026-12-01
```

### 3. Export sessions to Markdown, Plaintext, or JSON

```bash
# Export all installed harnesses to Markdown + Plaintext + INDEX.md + manifest.json
python3 sessions_bridge.py export --from all -o ./exported_chats --format both

# Export only Antigravity sessions with tool calls & reasoning summaries included
python3 sessions_bridge.py export --from antigravity --include-tools --include-reasoning -o ./agy_exports --format all
```

### 4. Cross-import sessions into any harness

Always preview with `--dry-run` before modifying another harness's store:

```bash
# Codex -> T3 Code
python3 sessions_bridge.py import --from codex --to t3 --dry-run --limit 10
python3 sessions_bridge.py import --from codex --to t3 --limit 10

# Antigravity -> Claude Code
python3 sessions_bridge.py import --from antigravity --to claude --limit 5

# OpenCode -> Cursor
python3 sessions_bridge.py import --from opencode --to cursor --limit 5

# T3 Code -> Codex
python3 sessions_bridge.py import --from t3 --to codex --limit 5

# Any harness -> Antigravity (default native local store, agy CLI, offline bundle, or API)
python3 sessions_bridge.py import --from t3 --to antigravity --limit 10
python3 sessions_bridge.py import --from claude --to antigravity --mode cli --session <id>
python3 sessions_bridge.py import --from codex --to antigravity --mode bundle --limit 10
```

### 5. Import from previously exported `.md` / `.txt` / `.json` files

```bash
python3 sessions_bridge.py import --from-exports ./exported_chats --to t3 --dry-run
python3 sessions_bridge.py import --from-exports ./exported_chats --to claude --limit 10
```

### 6. Delete sessions safely across any harness

Preview deletions with `--dry-run` first. File-based sessions are moved to macOS Trash by default (pass `--permanent` to unlink permanently), and SQLite/index stores are automatically backed up (`*.bak-*`) unless `--no-backup` is passed:

```bash
# Preview matching sessions before deleting
python3 sessions_bridge.py delete --from claude --session "old test" --dry-run

# Delete matching sessions (prompts for confirmation, or pass --yes)
python3 sessions_bridge.py delete --from codex --session-id <id> --yes

# Permanently unlink files instead of moving to macOS Trash
python3 sessions_bridge.py delete --from cursor --cwd /tmp/scratch --permanent --yes
```

## CLI Reference

### Source & filter options (`list`, `export`, `import`)

- `--from <harnesses>`: Comma-separated harness IDs or `all` (default: `all`).
- `--source <path>`: Explicit directory or file path when `--from` targets a single harness.
- `--from-exports <path>`: Load sessions from an exported `.md` / `.txt` / `.json` file or directory.
- `--session <substring>`: Filter by session ID or title substring.
- `--cwd <substring>`: Filter by workspace directory substring.
- `--since <iso-prefix>`: Filter sessions updated at or after an ISO date/timestamp (e.g., `2026-12-01`).
- `--limit <n>`: Maximum number of sessions (sorted newest-first).
- `--include-tools`: Include tool calls and tool outputs.
- `--include-reasoning`: Include non-encrypted reasoning/thinking summaries.
- `--include-developer`: Include developer/system notices.
- `--include-compacted`: Include context compaction markers.
- `--include-subagents`: Include subagent / sidechain sessions.
- `--keep-boilerplate`: Preserve harness XML/system wrappers (stripped by default for clean transcripts).

### Target options (`import`, `migrate`, `import-t3`, `import-agy`)

- `--to <harness>`: Target harness ID (`codex`, `claude`, `antigravity`, `t3`, `cursor`, `opencode`).
- `--target <path>` (or `--db`, `--bundle-dir`): Override the default target database or directory.
- `--overwrite`: Replace existing imported sessions instead of skipping them.
- `--no-backup`: Skip automatic SQLite `.bak-*` backup before writing to SQLite databases (`t3`, `codex`).
- `--max-messages <n>`: Cap imported messages per session (`0` = unlimited, default: `200`).
- `--project-id <id>`: Explicit T3 or Antigravity project ID (otherwise matched automatically by `cwd`).
- `--model <name>`: Override target model metadata.
- `--mode <local|cli|bundle|api>`: Antigravity import mode (default: `local`).
- `--t3-provider <name>`: Explicit T3 `default_provider` / `providerInstanceId`.
- `--dry-run`: Preview changes without writing files or modifying databases.

## Safety & Data Hygiene

- **Automatic SQLite backups**: Importing into SQLite-backed stores (`t3`, `codex` `state_5.sqlite`) creates a timestamped online backup (`*.bak-YYYYMMDDTHHMMSSZ`) before writing unless `--no-backup` is passed.
- **Idempotent by default**: Re-running `import` skips already-imported sessions unless `--overwrite` is set.
- **Clean transcripts**: Harness-injected wrappers (`<environment_context>`, `<INSTRUCTIONS>`, `<USER_REQUEST>`, `<ADDITIONAL_METADATA>`, `<system-reminder>`, `<user_query>`, etc.) are stripped by default during export and migration.
- **Standardized cross-harness pipeline**: All target adapters share `import_pipeline.py` for canonical ID mapping, monotonic timestamp normalization, boilerplate stripping, target-valid model mapping (including T3 `model-manifest.json` resolution & `v1_import` handoff), and atomic writes.

## Project Structure

```text
sessions_bridge/
  model.py                # Canonical Session, ChatMessage, ToolEvent, boilerplate stripping
  import_pipeline.py      # Standardized cross-harness preparation, model mapping & atomic writes
  exporters.py            # Markdown / Plaintext / JSON export + --from-exports re-parser
  cli.py                  # Unified CLI
  adapters/
    base.py               # HarnessAdapter interface, ImportOptions, LoadOptions
    codex.py              # Codex (.jsonl / .jsonl.zst / state_5.sqlite)
    claude.py             # Claude Code (~/.claude/projects)
    antigravity.py        # Antigravity / agy
    t3.py                 # T3 Code (~/.t3/userdata/statev2.sqlite)
    cursor.py             # Cursor (~/.cursor/projects) & Grok Build
    other.py              # OpenCode
codex_bridge/             # Backwards-compatible shim package
sessions_bridge.py        # Standalone CLI entrypoint
codex_export_import.py    # Legacy Codex-default CLI entrypoint
tests/                    # Unit & cross-harness integration tests
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](./LICENSE)
