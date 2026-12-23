from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from sessions_bridge import (
    ChatMessage,
    ImportOptions,
    LoadOptions,
    Session,
    ToolEvent,
    detect_all_harnesses,
    export_sessions,
    get_adapter,
    parse_exported_chat,
)
from sessions_bridge.cli import main as cli_main
from sessions_bridge.model import strip_harness_boilerplate


def _sample_session(source_harness: str = "codex", sid: str = "sess-12345678") -> Session:
    return Session(
        session_id=sid,
        source_harness=source_harness,
        title="Cross-harness migration test",
        created_at="2026-12-20T10:00:00Z",
        updated_at="2026-12-20T10:05:00Z",
        cwd="/tmp/demo-workspace",
        model="gpt-5.4",
        model_provider="openai",
        messages=[
            ChatMessage(
                role="user",
                text="How do I migrate sessions across harnesses?",
                raw_text="How do I migrate sessions across harnesses?",
                timestamp="2026-12-20T10:00:00Z",
            ),
            ChatMessage(
                role="assistant",
                text="Use sessions_bridge.py import --from codex --to claude.",
                raw_text="Use sessions_bridge.py import --from codex --to claude.",
                timestamp="2026-12-20T10:00:05Z",
                model="gpt-5.4",
                reasoning=["Checked adapters."],
                tools=[
                    ToolEvent(
                        kind="call",
                        name="run_command",
                        call_id="call_abc",
                        content='{"cmd":"ls"}',
                        timestamp="2026-12-20T10:00:02Z",
                    ),
                ],
            ),
        ],
    )


class SessionsBridgeTests(unittest.TestCase):
    def test_detect_all_harnesses_returns_expected_names(self) -> None:
        statuses = detect_all_harnesses()
        names = {s.name for s in statuses}
        for expected in ("codex", "claude", "antigravity", "t3", "cursor", "opencode"):
            self.assertIn(expected, names)
        self.assertNotIn("pi", names)
        self.assertNotIn("gemini-cli", names)

    def test_cross_harness_roundtrips_claude_cursor_codex_opencode(self) -> None:
        sample = _sample_session(source_harness="antigravity", sid="ag-9999")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Import into Claude -> read back via ClaudeAdapter
            claude_dir = root / "claude"
            claude = get_adapter("claude")
            res_c = claude.import_sessions([sample], ImportOptions(target=claude_dir))
            self.assertEqual(res_c[0].status, "imported")
            loaded_c = claude.load_sessions(LoadOptions(source=claude_dir / "projects", include_tools=True, include_reasoning=True))
            self.assertEqual(len(loaded_c), 1)
            self.assertEqual(loaded_c[0].source_harness, "claude")
            self.assertEqual(len(loaded_c[0].messages), 2)
            self.assertIn("How do I migrate", loaded_c[0].messages[0].text)
            self.assertEqual(len(loaded_c[0].messages[1].tools), 1)
            self.assertEqual(loaded_c[0].messages[1].reasoning, ["Checked adapters."])

            # Skip on second run, overwrite on overwrite=True
            self.assertEqual(claude.import_sessions([sample], ImportOptions(target=claude_dir))[0].status, "skipped_existing")
            self.assertEqual(claude.import_sessions([sample], ImportOptions(target=claude_dir, overwrite=True))[0].status, "overwritten")

            # 2. Import Claude session into Cursor -> read back via CursorAdapter
            cursor_dir = root / "cursor_projects"
            cursor = get_adapter("cursor")
            res_cur = cursor.import_sessions(loaded_c, ImportOptions(target=cursor_dir))
            self.assertEqual(res_cur[0].status, "imported")
            loaded_cur = cursor.load_sessions(LoadOptions(source=cursor_dir, include_tools=True))
            self.assertEqual(len(loaded_cur), 1)
            self.assertEqual(loaded_cur[0].source_harness, "cursor")
            self.assertEqual(len(loaded_cur[0].messages), 2)
            self.assertIn("How do I migrate", loaded_cur[0].messages[0].text)

            # 2b. Import Claude session into Grok Build daemon store -> read back via CursorAdapter
            grok_dir = root / "grok_daemon"
            res_grok = cursor.import_sessions(loaded_c, ImportOptions(target=grok_dir))
            self.assertEqual(res_grok[0].status, "imported")
            self.assertTrue((grok_dir / "sessions" / res_grok[0].target_id / "session.sqlite").exists())
            self.assertTrue((grok_dir / "sessions" / res_grok[0].target_id / "meta.json").exists())
            loaded_grok = cursor.load_sessions(LoadOptions(source=grok_dir, include_tools=True))
            self.assertEqual(len(loaded_grok), 1)
            self.assertEqual(loaded_grok[0].title, "Cross-harness migration test")
            self.assertEqual(len(loaded_grok[0].messages), 2)
            self.assertIn("How do I migrate", loaded_grok[0].messages[0].text)

            # 3. Import Cursor session into Codex -> read back via CodexAdapter
            codex_dir = root / "codex_home"
            codex = get_adapter("codex")
            res_cdx = codex.import_sessions(loaded_cur, ImportOptions(target=codex_dir))
            self.assertEqual(res_cdx[0].status, "imported")
            loaded_cdx = codex.load_sessions(LoadOptions(source=codex_dir / "sessions", include_tools=True))
            self.assertEqual(len(loaded_cdx), 1)
            self.assertEqual(loaded_cdx[0].source_harness, "codex")
            self.assertEqual(len(loaded_cdx[0].messages), 2)

            # Verify rollout JSONL uses integer ordinals and turn lifecycle events
            rollout_file = Path(res_cdx[0].detail)
            rollout_lines = [json.loads(line) for line in rollout_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual([r["ordinal"] for r in rollout_lines], list(range(len(rollout_lines))))
            self.assertIsInstance(rollout_lines[0]["ordinal"], int)
            self.assertEqual(rollout_lines[0]["payload"]["model_provider"], "openai")
            ev_types = [r["payload"].get("type") for r in rollout_lines if r["type"] == "event_msg"]
            self.assertEqual(ev_types, ["task_started", "user_message", "agent_message", "task_complete"])

            # Verify with live codex app-server if installed
            import shutil, subprocess, time, os
            if shutil.which("codex"):
                proc = subprocess.Popen(
                    ["codex", "app-server", "--listen", "stdio://"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env={**os.environ, "CODEX_HOME": str(codex_dir)},
                    text=True,
                )
                try:
                    def _send(obj: dict) -> None:
                        assert proc.stdin is not None
                        proc.stdin.write(json.dumps(obj) + "\n")
                        proc.stdin.flush()

                    _send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "test", "version": "0.1"}}})
                    assert proc.stdout is not None
                    while True:
                        line = proc.stdout.readline()
                        if not line or '"id":1' in line:
                            break
                    _send({"jsonrpc": "2.0", "method": "initialized"})
                    _send({"jsonrpc": "2.0", "id": 2, "method": "thread/read", "params": {"threadId": res_cdx[0].target_id, "includeTurns": True}})
                    _send({"jsonrpc": "2.0", "id": 3, "method": "thread/resume", "params": {"threadId": res_cdx[0].target_id}})
                    responses: dict[int, dict] = {}
                    deadline = time.time() + 10
                    while time.time() < deadline and len(responses) < 2:
                        line = proc.stdout.readline()
                        if not line:
                            break
                        parsed = json.loads(line)
                        if parsed.get("id") in (2, 3):
                            responses[parsed["id"]] = parsed
                    self.assertIn(2, responses)
                    self.assertIn(3, responses)
                    for rid in (2, 3):
                        self.assertIsNone(responses[rid].get("error"), responses[rid])
                        turns = responses[rid]["result"]["thread"]["turns"]
                        self.assertEqual(len(turns), 1)
                        self.assertEqual([it["type"] for it in turns[0]["items"]], ["userMessage", "agentMessage"])
                finally:
                    proc.kill()
                    proc.wait(timeout=5)

            # 4. Import into OpenCode SQLite (opencode.db) -> read back & verify overwrite/reasoning
            oc_dir = root / "opencode"
            oc = get_adapter("opencode")
            res_oc = oc.import_sessions([sample], ImportOptions(target=oc_dir))
            self.assertEqual(res_oc[0].status, "imported")
            self.assertTrue((oc_dir / "opencode.db").exists())
            loaded_oc = oc.load_sessions(LoadOptions(source=oc_dir, include_reasoning=True))
            self.assertEqual(len(loaded_oc), 1)
            self.assertEqual(loaded_oc[0].source_harness, "opencode")
            self.assertEqual(len(loaded_oc[0].messages), 2)
            self.assertIn("How do I migrate", loaded_oc[0].messages[0].text)
            self.assertEqual(loaded_oc[0].messages[1].reasoning, ["Checked adapters."])
            self.assertEqual(oc.import_sessions([sample], ImportOptions(target=oc_dir))[0].status, "skipped_existing")
            self.assertEqual(oc.import_sessions([sample], ImportOptions(target=oc_dir, overwrite=True))[0].status, "overwritten")

            # 4b. Legacy OpenCode JSON storage roundtrip
            oc_legacy = root / "opencode_legacy"
            (oc_legacy / "storage").mkdir(parents=True)
            self.assertEqual(oc.import_sessions([sample], ImportOptions(target=oc_legacy))[0].status, "imported")
            self.assertEqual(len(oc.load_sessions(LoadOptions(source=oc_legacy))), 1)

            # 5. Export and re-parse preserves source_harness
            exp_dir = root / "exports"
            exported = export_sessions(loaded_c, exp_dir, fmt="all")
            for f in exported[0]["files"]:
                reparsed = parse_exported_chat(Path(f))
                self.assertEqual(reparsed.source_harness, "claude")
                self.assertEqual(len(reparsed.messages), 2)

            # 6. CLI --from-exports on multi-format dir deduplicates to 1 session
            rc = cli_main(["import", "--from-exports", str(exp_dir), "--to", "claude", "--target", str(root / "cl2"), "--dry-run"])
            self.assertEqual(rc, 0)
            # 7. CLI show --json + --session-id exact filter
            rc_show = cli_main(["show", "--from", "claude", "--source", str(claude_dir / "projects"), "--session-id", loaded_c[0].session_id, "--json"])
            self.assertEqual(rc_show, 0)
            loaded_cl2_dry = get_adapter("claude").import_sessions(
                [parse_exported_chat(exp_dir / Path(exported[0]["files"][0]).name)],
                ImportOptions(target=root / "cl2"),
            )
            self.assertEqual(loaded_cl2_dry[0].status, "imported")

    def test_antigravity_read_and_t3_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ag_root = root / "antigravity"
            conv_id = "11111111-2222-3333-4444-555555555555"
            logs_dir = ag_root / "brain" / conv_id / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)

            # Create conversation_summaries.db
            cs_db = ag_root / "conversation_summaries.db"
            conn = sqlite3.connect(str(cs_db))
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    preview TEXT NOT NULL DEFAULT '',
                    step_count INTEGER NOT NULL DEFAULT 0,
                    last_modified_time TEXT NOT NULL,
                    workspace_uris TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT '',
                    agent_name TEXT NOT NULL DEFAULT '',
                    parent_conversation_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, 2, ?, ?, '', '', '', '', '')",
                (
                    conv_id,
                    "Sample Antigravity Chat",
                    "Sample Antigravity Chat",
                    "2026-12-22 10:00:00+00:00",
                    '["file:///tmp/ag-proj"]',
                ),
            )
            conn.commit()
            conn.close()

            records = [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-22T09:59:00Z",
                    "content": "<USER_REQUEST>\nFix the deploy script\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nfoo\n</ADDITIONAL_METADATA>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-22T09:59:30Z",
                    "model": "gemini-4-hydrogen",
                    "thinking": "Inspecting deploy script",
                    "content": "Updated deploy.sh and verified exit code 0.",
                },
            ]
            (logs_dir / "transcript.jsonl").write_text(
                "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
            )

            ag = get_adapter("antigravity")
            loaded = ag.load_sessions(LoadOptions(source=ag_root, include_reasoning=True))
            self.assertEqual(len(loaded), 1)
            s = loaded[0]
            self.assertEqual(s.title, "Sample Antigravity Chat")
            self.assertEqual(s.cwd, "/tmp/ag-proj")
            self.assertEqual(s.messages[0].text, "Fix the deploy script")
            self.assertEqual(s.messages[1].text, "Updated deploy.sh and verified exit code 0.")
            self.assertEqual(s.messages[1].reasoning, ["Inspecting deploy script"])

            # If real T3 statev2.sqlite exists, test importing Antigravity -> T3 -> reading back from T3 copy
            real_t3 = Path.home() / ".t3" / "userdata" / "statev2.sqlite"
            if real_t3.exists():
                tmp_t3 = root / "statev2.sqlite"
                src = sqlite3.connect(f"file:{real_t3}?mode=ro", uri=True)
                dst = sqlite3.connect(str(tmp_t3))
                src.backup(dst)
                dst.close()
                src.close()

                t3 = get_adapter("t3")
                res = t3.import_sessions(loaded, ImportOptions(target=tmp_t3, backup=False))
                self.assertEqual(res[0].status, "imported")
                self.assertEqual(res[0].target_id, f"import:antigravity:{conv_id}")

                t3_loaded = t3.load_sessions(LoadOptions(source=tmp_t3, session_filter=conv_id))
                self.assertEqual(len(t3_loaded), 1)
                self.assertEqual(t3_loaded[0].source_harness, "t3")
                self.assertEqual(t3_loaded[0].messages[0].text, "Fix the deploy script")

    def test_strip_heartbeat_and_wrapper_tags_across_roles(self) -> None:
        user_hb = (
            "<heartbeat>\n"
            "<automation_id>daily-check</automation_id>\n"
            "<current_time_iso>2026-11-20T01:32:26.220Z</current_time_iso>\n"
            "<instructions>\nCheck logs for errors.\n</instructions>\n"
            "</heartbeat>\n"
            "<external_codex_apps_open_page>foo</external_codex_apps_open_page>\n"
            "<in-app-browser-context>bar</in-app-browser-context>"
        )
        self.assertEqual(strip_harness_boilerplate(user_hb, "codex"), "Check logs for errors.")

        assistant_hb = (
            "<heartbeat>\n"
            "<automation_id>daily-check</automation_id>\n"
            "<decision>NOTIFY</decision>\n"
            "<message>All services healthy.</message>\n"
            "</heartbeat>\n"
            "<response-annotations>meta</response-annotations>\n"
            "<assistant_citations>cite</assistant_citations>\n"
            "<t3_context>ctx</t3_context>"
        )
        self.assertEqual(strip_harness_boilerplate(assistant_hb, "codex"), "All services healthy.")

        silent_hb = "<heartbeat><automation_id>a</automation_id><decision>NO_OP</decision></heartbeat>"
        self.assertEqual(strip_harness_boilerplate(silent_hb, "codex"), "[Heartbeat: NO_OP]")

        reply_wrapped = "<send_user_message_question_reply>Yes, run it.</send_user_message_question_reply>"
        self.assertEqual(strip_harness_boilerplate(reply_wrapped, "codex"), "Yes, run it.")

        cursor_wrapped = (
            "<open_and_recently_viewed_files>\nfoo.py\n</open_and_recently_viewed_files>\n"
            "<timestamp>Wednesday, Dec 23, 2026</timestamp>\n"
            "<message_address>t0u</message_address>\n"
            "<user_query>\nHello this is test chat\n</user_query>"
        )
        self.assertEqual(strip_harness_boilerplate(cursor_wrapped, "cursor"), "Hello this is test chat")

        # Verify Antigravity CLI defaults to "Gemini 3.8 Flash" and passes --app_data_dir antigravity
        ag = get_adapter("antigravity")
        sample = _sample_session(source_harness="cursor", sid="cur-ag-1")
        dry = ag.import_sessions([sample], ImportOptions(mode="cli", dry_run=True))
        self.assertEqual(dry[0].status, "dry_run")
        self.assertIn("Gemini 3.8 Flash", dry[0].detail)
        self.assertIn("--app_data_dir antigravity", dry[0].detail)

        # Verify CodexAdapter strips assistant & user tags when loading
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sfile = root / "sessions" / "2026" / "11" / "20" / "rollout-hb.jsonl"
            sfile.parent.mkdir(parents=True)
            rows = [
                {
                    "timestamp": "2026-11-20T01:32:26.000Z",
                    "type": "session_meta",
                    "payload": {"id": "hb-0001", "timestamp": "2026-11-20T01:32:26.000Z", "cwd": "/tmp"},
                },
                {
                    "timestamp": "2026-11-20T01:32:26.256Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": user_hb}],
                    },
                },
                {
                    "timestamp": "2026-11-20T01:33:47.504Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": assistant_hb}],
                    },
                },
            ]
            sfile.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            codex = get_adapter("codex")
            loaded = codex.load_sessions(LoadOptions(source=root / "sessions"))
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].messages[0].text, "Check logs for errors.")
            self.assertEqual(loaded[0].messages[1].text, "All services healthy.")

    def test_antigravity_local_store_import_and_roundtrip(self) -> None:
        ag = get_adapter("antigravity")
        sample = _sample_session(source_harness="cursor", sid="cursor-chat-42")
        with tempfile.TemporaryDirectory() as tmp:
            ag_root = Path(tmp) / "antigravity"

            dry = ag.import_sessions([sample], ImportOptions(target=ag_root, dry_run=True))
            self.assertEqual(dry[0].status, "dry_run")
            self.assertFalse((ag_root / "conversations").exists())

            res = ag.import_sessions(
                [sample],
                ImportOptions(target=ag_root),
            )
            self.assertEqual(res[0].status, "imported")
            cid = res[0].target_id
            conv_db = ag_root / "conversations" / f"{cid}.db"
            pbtxt = ag_root / "annotations" / f"{cid}.pbtxt"
            cs_db = ag_root / "conversation_summaries.db"
            self.assertTrue(conv_db.exists())
            self.assertTrue(pbtxt.exists())
            self.assertTrue(cs_db.exists())
            self.assertIn('title:"Cross-harness migration test"', pbtxt.read_text(encoding="utf-8"))

            # Verify DB contents
            c1 = sqlite3.connect(str(conv_db))
            meta_row = c1.execute("SELECT cascade_id, trajectory_type, source FROM trajectory_meta").fetchone()
            self.assertEqual(meta_row, (cid, 4, 1))
            step_rows = c1.execute("SELECT idx, step_type, status FROM steps ORDER BY idx").fetchall()
            self.assertEqual(step_rows, [(0, 14, 3), (1, 15, 3)])
            c1.close()

            c2 = sqlite3.connect(str(cs_db))
            sum_row = c2.execute(
                "SELECT title, step_count, source, app_data_dir, workspace_uris, length(raw_summary) "
                "FROM conversation_summaries WHERE conversation_id = ?",
                (cid,),
            ).fetchone()
            self.assertEqual(sum_row[0], "Cross-harness migration test")
            self.assertEqual(sum_row[1], 2)
            self.assertEqual(sum_row[2], "")
            self.assertEqual(sum_row[3], "antigravity")
            self.assertIn("file:///tmp/demo-workspace", sum_row[4])
            self.assertGreater(sum_row[5], 20)
            c2.close()

            # Duplicate skipped, overwrite replaces
            self.assertEqual(
                ag.import_sessions([sample], ImportOptions(target=ag_root))[0].status,
                "skipped_existing",
            )
            self.assertEqual(
                ag.import_sessions([sample], ImportOptions(target=ag_root, overwrite=True))[0].status,
                "overwritten",
            )

            # Read back via AntigravityAdapter
            loaded = ag.load_sessions(LoadOptions(source=ag_root, include_reasoning=True))
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].session_id, cid)
            self.assertEqual(loaded[0].title, "Cross-harness migration test")
            self.assertEqual(loaded[0].cwd, "/tmp/demo-workspace")
            self.assertIn("How do I migrate", loaded[0].messages[0].text)
            self.assertEqual(loaded[0].messages[1].reasoning, ["Checked adapters."])

            # Verify live `agy` CLI recognizes the local DB when installed
            import shutil, subprocess
            if shutil.which("agy"):
                proc = subprocess.run(
                    [
                        "agy",
                        "--gemini_dir",
                        str(Path(tmp)),
                        "--app_data_dir",
                        "antigravity",
                        "conversations",
                        "list",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
                self.assertIn(cid, proc.stdout)


if __name__ == "__main__":
    unittest.main()
