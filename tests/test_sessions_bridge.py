from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from sessions_bridge import (
    ChatMessage,
    DeleteOptions,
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

            # Verify DB contents & Antigravity initialization (user_version == 1, distinct tid, WAL-ready)
            c1 = sqlite3.connect(str(conv_db))
            user_ver = c1.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(user_ver, 1)
            meta_row = c1.execute("SELECT cascade_id, trajectory_type, source FROM trajectory_meta").fetchone()
            self.assertEqual(meta_row, (cid, 4, 1))
            traj_id = c1.execute("SELECT trajectory_id FROM trajectory_meta").fetchone()[0]
            self.assertNotEqual(traj_id, cid)
            step_rows = c1.execute("SELECT idx, step_type, status FROM steps ORDER BY idx").fetchall()
            self.assertEqual(step_rows, [(0, 14, 3), (1, 15, 3)])
            c1.close()

            # Verify broken user_version == 0 DB auto-repairs even without overwrite=True
            c_break = sqlite3.connect(str(conv_db))
            c_break.execute("PRAGMA user_version = 0")
            c_break.commit()
            c_break.close()
            res_repair = ag.import_sessions([sample], ImportOptions(target=ag_root, overwrite=False))
            self.assertEqual(res_repair[0].status, "overwritten")
            c_fixed = sqlite3.connect(str(conv_db))
            self.assertEqual(c_fixed.execute("PRAGMA user_version").fetchone()[0], 1)
            c_fixed.close()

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

    def test_standardized_import_pipeline_models_timestamps_and_cleaning(self) -> None:
        from sessions_bridge.import_pipeline import prepare_session_for_target

        messy = Session(
            session_id="opencode-weird-1",
            source_harness="opencode",
            title="",
            created_at="",
            updated_at="",
            cwd="/tmp/proj/../proj",
            model="big-pickle",
            messages=[
                ChatMessage(
                    role="user",
                    text="<environment_context>skip</environment_context>\n<user_query>First prompt</user_query>",
                    raw_text="First prompt",
                    timestamp="2026-12-23T12:00:05Z",
                ),
                ChatMessage(
                    role="assistant",
                    text="Sure, checking now.",
                    raw_text="Sure, checking now.",
                    timestamp="2026-12-23T12:00:01Z",  # out-of-order earlier timestamp
                ),
                ChatMessage(
                    role="user",
                    text="Follow up",
                    raw_text="Follow up",
                    timestamp="",  # missing timestamp
                ),
            ],
        )

        # Target = t3 maps foreign model ("big-pickle") -> valid codex manifest model
        p_t3 = prepare_session_for_target(messy, "t3", ImportOptions())
        assert p_t3 is not None
        self.assertEqual(p_t3.target_id, "import:opencode:opencode-weird-1")
        self.assertEqual(p_t3.target_driver, "codex")
        self.assertIn("gpt-", p_t3.target_model)
        self.assertEqual(p_t3.cwd, "/tmp/proj")
        self.assertEqual(p_t3.messages[0].text, "First prompt")
        # Timestamps strictly monotonic
        self.assertLess(p_t3.messages[0].timestamp, p_t3.messages[1].timestamp)
        self.assertLess(p_t3.messages[1].timestamp, p_t3.messages[2].timestamp)

        # Target = t3 with explicit claudeAgent / antigravity providers
        p_t3_cl = prepare_session_for_target(messy, "t3", ImportOptions(t3_provider="claudeAgent"))
        assert p_t3_cl is not None
        self.assertTrue(p_t3_cl.target_model.startswith("claude-"))
        p_t3_ag = prepare_session_for_target(messy, "t3", ImportOptions(t3_provider="antigravity"))
        assert p_t3_ag is not None
        self.assertTrue(p_t3_ag.target_model.startswith("gemini-"))

        # Target = claude / codex / antigravity map foreign models appropriately
        p_cl = prepare_session_for_target(messy, "claude", ImportOptions())
        p_cdx = prepare_session_for_target(messy, "codex", ImportOptions())
        p_ag = prepare_session_for_target(messy, "antigravity", ImportOptions())
        assert p_cl and p_cdx and p_ag
        self.assertTrue(p_cl.target_model.startswith("claude-"))
        self.assertTrue(p_cdx.target_model.startswith("gpt-"))
        self.assertTrue("gemini" in p_ag.target_model.lower())

    def test_antigravity_agyhub_summaries_pb_upsert_and_tombstone_removal(self) -> None:
        from sessions_bridge.adapters.antigravity import (
            _pb_extract_first_string_payload,
            _pb_field_bytes,
            _pb_field_str,
            _pb_read_fields,
            _pb_timestamp,
        )

        ag = get_adapter("antigravity")
        sample = _sample_session(source_harness="opencode", sid="oc-ag-pb-1")
        with tempfile.TemporaryDirectory() as tmp:
            ag_root = Path(tmp) / "antigravity"
            ag_root.mkdir(parents=True)
            pb_path = ag_root / "agyhub_summaries_proto.pb"

            from sessions_bridge.import_pipeline import compute_target_id
            expected_cid = compute_target_id("antigravity", sample)

            # Seed existing pb with another active entry + deleted tombstone for expected_cid
            other_entry = _pb_field_bytes(1, _pb_field_str(1, "keep-other-cid") + _pb_field_bytes(2, b"\x0a\x05Other"))
            tombstone = _pb_field_bytes(2, _pb_field_str(1, expected_cid) + _pb_field_bytes(2, _pb_timestamp(1000, 0)))
            pb_path.write_bytes(other_entry + tombstone)

            res = ag.import_sessions([sample], ImportOptions(target=ag_root, backup=False))
            self.assertEqual(res[0].status, "imported")
            self.assertEqual(res[0].target_id, expected_cid)

            fields = _pb_read_fields(pb_path.read_bytes())
            active_cids = [
                _pb_extract_first_string_payload(chunk)
                for fn, wt, chunk in fields
                if fn == 1 and wt == 2
            ]
            tombstone_cids = [
                _pb_extract_first_string_payload(chunk)
                for fn, wt, chunk in fields
                if fn == 2 and wt == 2
            ]
            self.assertIn("keep-other-cid", active_cids)
            self.assertIn(expected_cid, active_cids)
            self.assertNotIn(expected_cid, tombstone_cids)

            # Re-import with overwrite updates in place without duplicating field 1 entry
            res2 = ag.import_sessions([sample], ImportOptions(target=ag_root, overwrite=True, backup=False))
            self.assertEqual(res2[0].status, "overwritten")
            fields2 = _pb_read_fields(pb_path.read_bytes())
            active_cids2 = [
                _pb_extract_first_string_payload(chunk)
                for fn, wt, chunk in fields2
                if fn == 1 and wt == 2
            ]
            self.assertEqual(active_cids2.count(expected_cid), 1)

            # Verify missing pb entry auto-repairs even without overwrite=True
            pb_path.write_bytes(other_entry)
            res3 = ag.import_sessions([sample], ImportOptions(target=ag_root, overwrite=False, backup=False))
            self.assertEqual(res3[0].status, "overwritten")
            fields3 = _pb_read_fields(pb_path.read_bytes())
            active_cids3 = [
                _pb_extract_first_string_payload(chunk)
                for fn, wt, chunk in fields3
                if fn == 1 and wt == 2
            ]
            self.assertIn(expected_cid, active_cids3)

    def test_t3_v1_import_continuation_and_visibility_contract(self) -> None:
        real_t3 = Path.home() / ".t3" / "userdata" / "statev2.sqlite"
        if not real_t3.exists():
            self.skipTest("~/.t3/userdata/statev2.sqlite not present")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tmp_t3 = root / "statev2.sqlite"
            src = sqlite3.connect(f"file:{real_t3}?mode=ro", uri=True)
            dst = sqlite3.connect(str(tmp_t3))
            src.backup(dst)
            dst.close()
            src.close()

            samples = [
                _sample_session(source_harness="codex", sid="cdx-t3-fix-1"),
                Session(
                    session_id="oc-t3-fix-1",
                    source_harness="opencode",
                    title="OpenCode -> T3 test",
                    created_at="2026-12-23T10:00:00Z",
                    updated_at="2026-12-23T10:05:00Z",
                    cwd="/tmp",
                    model="big-pickle",
                    messages=[
                        ChatMessage(role="user", text="Hi", raw_text="Hi", timestamp="2026-12-23T10:00:00Z"),
                        ChatMessage(role="assistant", text="Hello", raw_text="Hello", timestamp="2026-12-23T10:00:05Z"),
                    ],
                ),
            ]
            t3 = get_adapter("t3")
            res = t3.import_sessions(samples, ImportOptions(target=tmp_t3, backup=False, overwrite=True))
            self.assertEqual([r.status for r in res], ["imported", "imported"])

            conn = sqlite3.connect(str(tmp_t3))
            try:
                for r in res:
                    tid = r.target_id
                    row = conn.execute(
                        "SELECT default_provider, active_provider_thread_id, deleted_at, payload_json "
                        "FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                        (tid,),
                    ).fetchone()
                    self.assertIsNotNone(row)
                    driver, active_pt, deleted_at, pjson = row
                    self.assertEqual(driver, "codex")
                    self.assertIsNone(active_pt)
                    self.assertIsNone(deleted_at)
                    payload = json.loads(pjson)
                    self.assertEqual(payload["historyOrigin"], "v1_import")
                    self.assertIsNone(payload["activeProviderThreadId"])
                    self.assertIsNone(payload["settledOverride"])
                    self.assertIsNone(payload["settledAt"])
                    self.assertIsNone(payload["unsettledAt"])
                    self.assertEqual(payload["pullRequests"], [])
                    self.assertIsNone(payload["titleRegeneration"])
                    self.assertFalse(payload["titleRenamed"])
                    self.assertNotEqual(payload["modelSelection"]["model"], "big-pickle")

                    pt_count = conn.execute(
                        "SELECT count(*) FROM orchestration_v2_projection_provider_threads WHERE thread_id = ?",
                        (tid,),
                    ).fetchone()[0]
                    rt_count = conn.execute(
                        "SELECT count(*) FROM provider_session_runtime WHERE thread_id = ?",
                        (tid,),
                    ).fetchone()[0]
                    self.assertEqual(pt_count, 0)
                    self.assertEqual(rt_count, 0)

                    ti_count = conn.execute(
                        "SELECT item_count FROM orchestration_v2_projection_turn_item_counts WHERE thread_id = ? AND run_key = ''",
                        (tid,),
                    ).fetchone()[0]
                    th_count = conn.execute(
                        "SELECT item_count FROM orchestration_v2_projection_thread_item_counts WHERE thread_id = ?",
                        (tid,),
                    ).fetchone()[0]
                    self.assertEqual(ti_count, 2)
                    self.assertEqual(th_count, 2)

                    ev_types = [
                        row[0]
                        for row in conn.execute(
                            "SELECT event_type FROM orchestration_events WHERE aggregate_kind = 'thread' AND stream_id = ? ORDER BY stream_version",
                            (tid,),
                        ).fetchall()
                    ]
                    self.assertIn("thread.created", ev_types)
                    self.assertIn("message.updated", ev_types)
                    self.assertIn("turn-item.updated", ev_types)

                # Overwrite again cleanly deletes & recreates events without unique constraint errors
                res2 = t3.import_sessions(samples, ImportOptions(target=tmp_t3, backup=False, overwrite=True))
                self.assertEqual([r.status for r in res2], ["overwritten", "overwritten"])
            finally:
                conn.close()

    def test_full_cross_harness_matrix_every_source_to_every_target(self) -> None:
        sources = ("codex", "claude", "antigravity", "t3", "cursor", "opencode", "exports")
        targets = ("codex", "claude", "antigravity", "cursor", "opencode")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for src in sources:
                sess = _sample_session(source_harness=src, sid=f"mat-{src}-01")
                for tgt in targets:
                    tdir = root / f"{src}_to_{tgt}"
                    adapter = get_adapter(tgt)
                    res = adapter.import_sessions([sess], ImportOptions(target=tdir, backup=False))
                    self.assertEqual(len(res), 1, f"{src}->{tgt}")
                    self.assertEqual(res[0].status, "imported", f"{src}->{tgt}: {res[0].error}")
                    self.assertEqual(res[0].message_count, 2, f"{src}->{tgt}")

                    load_src = tdir / "projects" if tgt == "claude" else (tdir / "sessions" if tgt == "codex" else tdir)
                    loaded = adapter.load_sessions(LoadOptions(source=load_src))
                    self.assertGreaterEqual(len(loaded), 1, f"roundtrip {src}->{tgt}")

            real_t3 = Path.home() / ".t3" / "userdata" / "statev2.sqlite"
            if real_t3.exists():
                tmp_t3 = root / "matrix_statev2.sqlite"
                src_conn = sqlite3.connect(f"file:{real_t3}?mode=ro", uri=True)
                dst_conn = sqlite3.connect(str(tmp_t3))
                src_conn.backup(dst_conn)
                dst_conn.close()
                src_conn.close()
                t3_adapter = get_adapter("t3")
                for src in sources:
                    sess = _sample_session(source_harness=src, sid=f"mat-{src}-t3")
                    res = t3_adapter.import_sessions([sess], ImportOptions(target=tmp_t3, backup=False, overwrite=True))
                    self.assertEqual(len(res), 1, f"{src}->t3")
                    self.assertIn(res[0].status, ("imported", "overwritten"), f"{src}->t3: {res[0].error}")
                    loaded_t3 = t3_adapter.load_sessions(LoadOptions(source=tmp_t3, session_filter=f"mat-{src}-t3"))
                    self.assertEqual(len(loaded_t3), 1, f"roundtrip {src}->t3")


    def test_opencode_project_resolution_model_mapping_and_cli_compat(self) -> None:
        import hashlib
        import os
        import subprocess
        from sessions_bridge.adapters.other import _find_opencode_cli, _resolve_opencode_project
        from sessions_bridge.import_pipeline import resolve_opencode_provider_and_model

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain_dir = root / "plain-scratch"
            plain_dir.mkdir(parents=True)
            canon_plain = os.path.realpath(str(plain_dir))

            res_plain = _resolve_opencode_project(str(plain_dir))
            self.assertEqual(res_plain.project_id, hashlib.sha1(f"directory:{canon_plain}".encode("utf-8")).hexdigest())
            self.assertEqual(res_plain.worktree, canon_plain)
            self.assertEqual(res_plain.subpath, "")
            self.assertIsNone(res_plain.vcs)

            # Git repo with origin remote + nested subpath
            repo_dir = root / "git-repo"
            sub_dir = repo_dir / "packages" / "app"
            sub_dir.mkdir(parents=True)
            canon_repo = os.path.realpath(str(repo_dir))
            subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(repo_dir), "remote", "add", "origin", "https://github.com/Man-Jain/sessions-bridge.git"],
                check=True,
                capture_output=True,
            )
            res_sub = _resolve_opencode_project(str(sub_dir))
            self.assertEqual(
                res_sub.project_id,
                hashlib.sha1(b"git-remote:github.com/Man-Jain/sessions-bridge").hexdigest(),
            )
            self.assertEqual(res_sub.worktree, canon_repo)
            self.assertEqual(res_sub.directory, os.path.realpath(str(sub_dir)))
            self.assertEqual(res_sub.subpath, "packages/app")
            self.assertEqual(res_sub.vcs, "git")

            # Model resolution: antigravity / T3 synthetic slugs map to valid OpenCode provider/model
            t3_agy_sess = Session(
                session_id="t3-test-chat-1",
                source_harness="t3",
                title="Test chat",
                created_at="2026-12-23T15:00:00Z",
                updated_at="2026-12-23T15:01:00Z",
                cwd=str(plain_dir),
                model="gemini-4-hydrogen",
                model_provider="antigravity",
                messages=[
                    ChatMessage(role="user", text="hi", raw_text="hi", timestamp="2026-12-23T15:00:00Z"),
                    ChatMessage(role="assistant", text="Hello! How can I help?", raw_text="Hello! How can I help?", timestamp="2026-12-23T15:00:05Z", reasoning=["Thinking briefly"]),
                ],
            )
            self.assertEqual(
                resolve_opencode_provider_and_model(t3_agy_sess, ImportOptions(), connected_providers={"opencode"}),
                ("opencode", "big-pickle"),
            )
            # Connected provider preserves compatible model, rejects synthetic T3-only slug
            cdx_sess = _sample_session(source_harness="codex", sid="cdx-oc-1")
            self.assertEqual(
                resolve_opencode_provider_and_model(cdx_sess, ImportOptions(), connected_providers={"opencode", "openai"}),
                ("openai", "gpt-5.4"),
            )
            self.assertEqual(
                resolve_opencode_provider_and_model(cdx_sess, ImportOptions(), connected_providers={"opencode"}),
                ("opencode", "big-pickle"),
            )

            # Seed broken legacy opencode.db row (old wrong hash + antigravity/gemini-4-hydrogen) and verify auto-repair
            oc_data = root / "oc_data" / "opencode"
            oc_db = oc_data / "opencode.db"
            oc = get_adapter("opencode")
            first_res = oc.import_sessions([t3_agy_sess], ImportOptions(target=oc_db))
            self.assertEqual(first_res[0].status, "imported")
            sid = first_res[0].target_id

            wrong_pid = hashlib.sha1(canon_plain.encode("utf-8")).hexdigest()
            conn = sqlite3.connect(str(oc_db))
            conn.execute(
                "INSERT OR IGNORE INTO project (id, worktree, vcs, time_created, time_updated, time_active, sandboxes) VALUES (?, ?, NULL, 1, 1, 1, '[]')",
                (wrong_pid, canon_plain),
            )
            conn.execute(
                "UPDATE session_v2 SET project_id = ?, model = ? WHERE id = ?",
                (wrong_pid, json.dumps({"id": "gemini-4-hydrogen", "providerID": "antigravity"}), sid),
            )
            conn.commit()
            conn.close()

            repair_res = oc.import_sessions([t3_agy_sess], ImportOptions(target=oc_db, overwrite=False))
            self.assertEqual(repair_res[0].status, "overwritten")
            skip_res = oc.import_sessions([t3_agy_sess], ImportOptions(target=oc_db, overwrite=False))
            self.assertEqual(skip_res[0].status, "skipped_existing")

            conn = sqlite3.connect(str(oc_db))
            srow = conn.execute("SELECT project_id, model FROM session_v2 WHERE id = ?", (sid,)).fetchone()
            self.assertEqual(srow[0], res_plain.project_id)
            self.assertEqual(json.loads(srow[1]), {"id": "big-pickle", "providerID": "opencode", "variant": "default"})
            orphan_wrong = conn.execute("SELECT COUNT(*) FROM project WHERE id = ?", (wrong_pid,)).fetchone()[0]
            self.assertEqual(orphan_wrong, 0)
            conn.close()

            # Also import git subpath session and verify real opencode-cli sees both
            git_sess = Session(
                session_id="t3-git-chat-1",
                source_harness="t3",
                title="Git Subdir Session",
                created_at="2026-12-23T15:02:00Z",
                updated_at="2026-12-23T15:03:00Z",
                cwd=str(sub_dir),
                model="gpt-6-luna",
                model_provider="codex",
                messages=[
                    ChatMessage(role="user", text="Check repo", raw_text="Check repo", timestamp="2026-12-23T15:02:00Z"),
                    ChatMessage(role="assistant", text="Looks clean.", raw_text="Looks clean.", timestamp="2026-12-23T15:02:05Z"),
                ],
            )
            res_git = oc.import_sessions([git_sess], ImportOptions(target=oc_db))
            self.assertEqual(res_git[0].status, "imported")

            oc_cli = _find_opencode_cli()
            if oc_cli:
                env = {
                    **os.environ,
                    "HOME": str(root / "oc_home"),
                    "XDG_DATA_HOME": str(root / "oc_data"),
                    "XDG_CONFIG_HOME": str(root / "oc_config"),
                    "XDG_STATE_HOME": str(root / "oc_state"),
                    "XDG_CACHE_HOME": str(root / "oc_cache"),
                }
                for d in ("oc_home", "oc_config", "oc_state", "oc_cache"):
                    (root / d).mkdir(exist_ok=True)
                lst = subprocess.run(
                    [oc_cli, "session", "list", "--standalone", "--format", "json"],
                    cwd=str(plain_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(lst.returncode, 0, lst.stderr or lst.stdout)
                listed_plain_ids = {item["id"] for item in json.loads(lst.stdout)}
                self.assertIn(sid, listed_plain_ids)
                self.assertNotIn(res_git[0].target_id, listed_plain_ids)

                lst_git = subprocess.run(
                    [oc_cli, "session", "list", "--standalone", "--format", "json"],
                    cwd=str(sub_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(lst_git.returncode, 0, lst_git.stderr or lst_git.stdout)
                listed_git_ids = {item["id"] for item in json.loads(lst_git.stdout)}
                self.assertIn(res_git[0].target_id, listed_git_ids)
                self.assertNotIn(sid, listed_git_ids)

                exp = subprocess.run(
                    [oc_cli, "session", "export", sid, "--standalone"],
                    cwd=str(plain_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(exp.returncode, 0, exp.stderr or exp.stdout)
                exported = json.loads(exp.stdout)
                self.assertEqual(exported["info"]["projectID"], res_plain.project_id)
                self.assertEqual(exported["info"]["model"], {"id": "big-pickle", "providerID": "opencode", "variant": "default"})
                chat_msgs = [m for m in exported["messages"] if m.get("type") in ("user", "assistant")]
                self.assertEqual(len(chat_msgs), 2)
                self.assertEqual(chat_msgs[0]["text"], "hi")
                self.assertEqual(chat_msgs[1]["content"][-1]["text"], "Hello! How can I help?")

            # Verify OpenCode Desktop (Rune) sidebar registration adds project_id to usedProjectIDs and clears boot cache
            rune_db = root / "rune" / "opencode.sqlite"
            rune_db.parent.mkdir(parents=True)
            rconn = sqlite3.connect(str(rune_db))
            rconn.execute("CREATE TABLE state (name TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY (name, key))")
            rconn.execute("CREATE TABLE boot (id INTEGER PRIMARY KEY, data BLOB NOT NULL)")
            rconn.execute("CREATE TABLE journal (id INTEGER PRIMARY KEY, data BLOB NOT NULL)")
            rconn.execute("CREATE TABLE journal_meta (id INTEGER PRIMARY KEY, location BLOB NOT NULL)")
            rconn.execute(
                "INSERT INTO state (name, key, value, updated_at) VALUES ('opencode.global.dat', 'server', ?, 1)",
                (json.dumps({"hidden": {"local": [res_plain.project_id]}, "usedProjectIDs": {"local": ["existing-id"]}, "closedProjectIDs": {"local": [res_plain.project_id]}}),),
            )
            rconn.execute(
                "INSERT INTO state (name, key, value, updated_at) VALUES ('opencode.global.dat', 'layout', ?, 1)",
                (json.dumps({"home": {"selection": {"server": "sidecar", "directory": "/tmp/old"}}}),),
            )
            rconn.execute("INSERT INTO boot (id, data) VALUES (1, ?)", (b"stale",))
            rconn.commit()
            rconn.close()

            newly_reg, blocked = oc._register_desktop_projects(
                rune_db,
                [(res_plain.project_id, res_plain.worktree, 9999)],
                preferred_directory=res_plain.worktree,
                check_running=False,
            )
            self.assertFalse(blocked)
            self.assertEqual(newly_reg, {res_plain.project_id})

            rconn = sqlite3.connect(str(rune_db))
            srv_after = json.loads(rconn.execute("SELECT value FROM state WHERE name='opencode.global.dat' AND key='server'").fetchone()[0])
            self.assertEqual(srv_after["usedProjectIDs"]["local"], ["existing-id", res_plain.project_id])
            self.assertNotIn(res_plain.project_id, srv_after["closedProjectIDs"]["local"])
            self.assertNotIn(res_plain.project_id, srv_after["hidden"].get("local", []))
            lay_after = json.loads(rconn.execute("SELECT value FROM state WHERE name='opencode.global.dat' AND key='layout'").fetchone()[0])
            self.assertEqual(lay_after["home"]["selection"]["directory"], res_plain.worktree)
            self.assertEqual(rconn.execute("SELECT COUNT(*) FROM boot").fetchone()[0], 0)
            rconn.close()

    def test_t3_import_supports_older_schema_without_migrated_columns(self) -> None:
        """T3 databases before recent migrations lack cjk_bigrams, search_text, inline_work_output, etc."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t3_db = root / "legacy_statev2.sqlite"
            conn = sqlite3.connect(str(t3_db))
            conn.executescript(
                """
                CREATE TABLE projection_projects (
                    project_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    workspace_root TEXT NOT NULL,
                    scripts_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT
                );
                CREATE TABLE orchestration_v2_projection_threads (
                    thread_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    default_provider TEXT NOT NULL,
                    runtime_mode TEXT NOT NULL,
                    interaction_mode TEXT NOT NULL,
                    active_provider_thread_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    archived_at TEXT,
                    deleted_at TEXT,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_messages (
                    message_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    run_id TEXT,
                    node_id TEXT,
                    role TEXT NOT NULL,
                    streaming INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_turn_items (
                    turn_item_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    run_id TEXT,
                    node_id TEXT,
                    provider_thread_id TEXT,
                    provider_turn_id TEXT,
                    parent_item_id TEXT,
                    ordinal INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    aggregate_kind TEXT NOT NULL,
                    stream_id TEXT NOT NULL,
                    stream_version INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    command_id TEXT,
                    causation_event_id TEXT,
                    correlation_id TEXT,
                    actor_kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL
                );
                """
            )
            conn.commit()
            conn.close()

            sess = _sample_session(source_harness="claude", sid="claude-legacy-t3")
            t3 = get_adapter("t3")
            res = t3.import_sessions([sess], ImportOptions(target=t3_db, backup=False))
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0].status, "imported")

            loaded = t3.load_sessions(LoadOptions(source=t3_db, session_filter="claude-legacy-t3"))
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].messages[0].text, sess.messages[0].text)

    def test_project_preservation_t3_claude_antigravity_codex_cursor(self) -> None:
        import os
        import subprocess
        from sessions_bridge.adapters.claude import decode_claude_project_slug, encode_claude_project_slug
        from sessions_bridge.import_pipeline import resolve_project_workspace_root

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create real project directories (one git repo + linked worktree, one hyphenated dir)
            hyphen_proj = root / "my-hyphen-app"
            hyphen_proj.mkdir(parents=True)
            real_hyphen_proj = os.path.realpath(str(hyphen_proj))

            git_repo = root / "main-git-repo"
            git_repo.mkdir(parents=True)
            real_git_repo = os.path.realpath(str(git_repo))
            subprocess.run(["git", "-C", str(git_repo), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(git_repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(git_repo), "config", "user.name", "Test"], check=True, capture_output=True)
            (git_repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(git_repo), "add", "README.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(git_repo), "commit", "-m", "init"], check=True, capture_output=True)
            linked_wt = root / "wt-feature"
            subprocess.run(["git", "-C", str(git_repo), "worktree", "add", str(linked_wt), "-b", "feat/proj"], check=True, capture_output=True)

            self.assertEqual(
                os.path.realpath(resolve_project_workspace_root(str(linked_wt))),
                real_git_repo,
            )

            # 1. Claude origin hyphenated slug decode without explicit cwd in JSONL
            claude_proj_dir = root / "claude" / "projects" / encode_claude_project_slug(real_hyphen_proj)
            claude_proj_dir.mkdir(parents=True)
            cl_sid = "11111111-aaaa-bbbb-cccc-222222222222"
            (claude_proj_dir / f"{cl_sid}.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "user",
                                "sessionId": cl_sid,
                                "timestamp": "2026-12-24T10:00:00Z",
                                "message": {"role": "user", "content": "Hello hyphen project"},
                            }
                        ),
                        json.dumps(
                            {
                                "type": "assistant",
                                "sessionId": cl_sid,
                                "timestamp": "2026-12-24T10:00:05Z",
                                "message": {"role": "assistant", "model": "claude-sonnet-4-5", "content": [{"type": "text", "text": "Hi!"}]},
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(decode_claude_project_slug(encode_claude_project_slug(real_hyphen_proj)), real_hyphen_proj)
            claude = get_adapter("claude")
            loaded_cl = claude.load_sessions(LoadOptions(source=root / "claude" / "projects"))
            self.assertEqual(len(loaded_cl), 1)
            self.assertEqual(loaded_cl[0].cwd, real_hyphen_proj)

            # 2. Import Claude session into T3 DB with only "No project" -> auto-creates project + project.created event
            t3_db = root / "t3_statev2.sqlite"
            conn = sqlite3.connect(str(t3_db))
            conn.executescript(
                """
                CREATE TABLE projection_projects (
                    project_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    workspace_root TEXT NOT NULL,
                    default_model_id TEXT,
                    default_model_selection_json TEXT,
                    scripts_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT
                );
                CREATE TABLE orchestration_v2_projection_threads (
                    thread_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    default_provider TEXT NOT NULL,
                    runtime_mode TEXT NOT NULL,
                    interaction_mode TEXT NOT NULL,
                    active_provider_thread_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    archived_at TEXT,
                    deleted_at TEXT,
                    payload_json TEXT NOT NULL,
                    provider_instance_id TEXT,
                    fork_run_ids_json TEXT
                );
                CREATE TABLE orchestration_v2_projection_messages (
                    message_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    run_id TEXT,
                    node_id TEXT,
                    role TEXT NOT NULL,
                    streaming INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_turn_items (
                    turn_item_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    run_id TEXT,
                    node_id TEXT,
                    provider_thread_id TEXT,
                    provider_turn_id TEXT,
                    parent_item_id TEXT,
                    ordinal INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    aggregate_kind TEXT NOT NULL,
                    stream_id TEXT NOT NULL,
                    stream_version INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    command_id TEXT,
                    causation_event_id TEXT,
                    correlation_id TEXT,
                    actor_kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    application_event_version INTEGER
                );
                CREATE TABLE provider_session_runtime (
                    thread_id TEXT PRIMARY KEY,
                    provider_name TEXT,
                    adapter_key TEXT,
                    runtime_mode TEXT,
                    status TEXT,
                    last_seen_at TEXT,
                    resume_cursor_json TEXT,
                    runtime_payload_json TEXT
                );
                """
            )
            scratch_dir = str(Path.home() / ".t3" / "scratch")
            conn.execute(
                "INSERT INTO projection_projects (project_id, title, workspace_root, scripts_json, created_at, updated_at) VALUES (?, ?, ?, '[]', ?, ?)",
                ("no-proj-id", "No project", scratch_dir, "2026-12-24T09:00:00Z", "2026-12-24T09:00:00Z"),
            )
            conn.commit()
            conn.close()

            t3 = get_adapter("t3")
            dry_t3 = t3.import_sessions(loaded_cl, ImportOptions(target=t3_db, backup=False, dry_run=True))
            self.assertEqual(dry_t3[0].status, "dry_run")
            conn = sqlite3.connect(str(t3_db))
            self.assertEqual(conn.execute("SELECT count(*) FROM projection_projects").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM orchestration_events").fetchone()[0], 0)
            conn.close()

            res_t3 = t3.import_sessions(loaded_cl, ImportOptions(target=t3_db, backup=False))
            self.assertEqual(res_t3[0].status, "imported")
            conn = sqlite3.connect(str(t3_db))
            proj_rows = conn.execute(
                "SELECT project_id, title, workspace_root FROM projection_projects WHERE project_id != 'no-proj-id'"
            ).fetchall()
            self.assertEqual(len(proj_rows), 1)
            created_pid, created_ptitle, created_root = proj_rows[0]
            self.assertEqual(created_ptitle, "my-hyphen-app")
            self.assertEqual(created_root, real_hyphen_proj)
            th_row = conn.execute(
                "SELECT project_id, payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                (res_t3[0].target_id,),
            ).fetchone()
            self.assertEqual(th_row[0], created_pid)
            self.assertIsNone(json.loads(th_row[1])["worktreePath"])
            proj_ev = conn.execute(
                "SELECT event_type, stream_id, payload_json FROM orchestration_events WHERE aggregate_kind = 'project'"
            ).fetchone()
            self.assertIsNotNone(proj_ev)
            self.assertEqual(proj_ev[0], "project.created")
            self.assertEqual(proj_ev[1], created_pid)
            self.assertEqual(json.loads(proj_ev[2])["workspaceRoot"], real_hyphen_proj)

            # T3 origin keeps proj_root when runtime cwd is a transient /.t3/worktrees/ path
            conn.execute(
                "INSERT INTO provider_session_runtime (thread_id, runtime_payload_json) VALUES (?, ?)",
                (res_t3[0].target_id, json.dumps({"cwd": "/Users/manankpatni/.t3/worktrees/tmp-wt-123"})),
            )
            conn.commit()
            conn.close()
            loaded_t3 = t3.load_sessions(LoadOptions(source=t3_db, session_filter=cl_sid))
            self.assertEqual(len(loaded_t3), 1)
            self.assertEqual(loaded_t3[0].cwd, real_hyphen_proj)

            # 3. Import linked worktree session into Antigravity -> creates config/projects/<pid>.json & FTS workspace/project,
            #    and origin read recovers cwd from config/projects/<pid>.json when workspace_uris is empty.
            ag_root = root / "gemini" / "antigravity"
            ag = get_adapter("antigravity")
            wt_sess = Session(
                session_id="wt-ag-1",
                source_harness="t3",
                title="Worktree feature chat",
                created_at="2026-12-24T11:00:00Z",
                updated_at="2026-12-24T11:05:00Z",
                cwd=str(linked_wt),
                messages=[
                    ChatMessage(role="user", text="Implement feature", raw_text="Implement feature", timestamp="2026-12-24T11:00:00Z"),
                    ChatMessage(role="assistant", text="Done.", raw_text="Done.", timestamp="2026-12-24T11:01:00Z"),
                ],
            )
            dry_ag = ag.import_sessions([wt_sess], ImportOptions(target=ag_root, backup=False, dry_run=True))
            self.assertEqual(dry_ag[0].status, "dry_run")
            self.assertFalse((ag_root.parent / "config" / "projects").exists())

            # Pre-create conversations_fts schema matching real Antigravity DB (let adapter create conversation_summaries)
            ag_root.mkdir(parents=True, exist_ok=True)
            seed_cs = sqlite3.connect(str(ag_root / "conversation_summaries.db"))
            seed_cs.execute(
                """
                CREATE TABLE conversations_fts (
                    conversation_id TEXT,
                    chunk_index INTEGER,
                    chunk_first_step INTEGER,
                    chunk_last_step INTEGER,
                    last_modified_time INTEGER,
                    step_count INTEGER,
                    last_step_created_at INTEGER,
                    archived INTEGER,
                    user_step_byte_offsets TEXT,
                    agent_step_byte_offsets TEXT,
                    title TEXT,
                    workspace TEXT,
                    project TEXT,
                    user_body TEXT,
                    agent_body TEXT
                )
                """
            )
            seed_cs.commit()
            seed_cs.close()

            res_ag = ag.import_sessions([wt_sess], ImportOptions(target=ag_root, backup=False))
            self.assertEqual(res_ag[0].status, "imported")
            cfg_files = list((ag_root.parent / "config" / "projects").glob("*.json"))
            self.assertEqual(len(cfg_files), 1)
            cfg_obj = json.loads(cfg_files[0].read_text(encoding="utf-8"))
            self.assertEqual(cfg_obj["name"], "main-git-repo")
            folder_uri = cfg_obj["projectResources"]["resources"][0]["folderUri"]
            self.assertEqual(os.path.realpath(folder_uri.replace("file://", "")), real_git_repo)

            cs_conn = sqlite3.connect(str(ag_root / "conversation_summaries.db"))
            s_row = cs_conn.execute(
                "SELECT project_id FROM conversation_summaries WHERE conversation_id = ?",
                (res_ag[0].target_id,),
            ).fetchone()
            self.assertEqual(s_row[0], cfg_obj["id"])
            fts_row = cs_conn.execute(
                "SELECT workspace, project FROM conversations_fts WHERE conversation_id = ? AND chunk_index = -1",
                (res_ag[0].target_id,),
            ).fetchone()
            self.assertEqual(fts_row, ("main-git-repo", "main-git-repo"))
            # Simulate empty workspace_uris in summaries DB -> load_sessions resolves cwd from config/projects/<pid>.json
            cs_conn.execute(
                "UPDATE conversation_summaries SET workspace_uris = '[]' WHERE conversation_id = ?",
                (res_ag[0].target_id,),
            )
            cs_conn.commit()
            cs_conn.close()

            loaded_ag = ag.load_sessions(LoadOptions(source=ag_root))
            self.assertEqual(len(loaded_ag), 1)
            self.assertEqual(os.path.realpath(loaded_ag[0].cwd), real_git_repo)

            # Non-project cwd ($HOME) maps Antigravity to outside-of-project without adding config/projects files
            home_sess = Session(
                session_id="home-ag-1",
                source_harness="codex",
                title="Home scratch",
                created_at="2026-12-24T12:00:00Z",
                updated_at="2026-12-24T12:01:00Z",
                cwd=str(Path.home()),
                messages=[ChatMessage(role="user", text="hi", raw_text="hi", timestamp="2026-12-24T12:00:00Z")],
            )
            res_home_ag = ag.import_sessions([home_sess], ImportOptions(target=ag_root, backup=False))
            self.assertEqual(len(list((ag_root.parent / "config" / "projects").glob("*.json"))), 1)
            cs_conn = sqlite3.connect(str(ag_root / "conversation_summaries.db"))
            home_pid = cs_conn.execute(
                "SELECT project_id FROM conversation_summaries WHERE conversation_id = ?",
                (res_home_ag[0].target_id,),
            ).fetchone()[0]
            cs_conn.close()
            self.assertEqual(home_pid, "outside-of-project")

            # 4. Codex .codex-global-state.json project assignment on import & worktree fallback on origin read
            codex_home = root / "codex_home"
            codex = get_adapter("codex")
            self.assertEqual(codex.import_sessions(loaded_cl, ImportOptions(target=codex_home, dry_run=True))[0].status, "dry_run")
            self.assertFalse((codex_home / ".codex-global-state.json").exists())

            res_cdx = codex.import_sessions(loaded_cl, ImportOptions(target=codex_home, backup=False))
            self.assertEqual(res_cdx[0].status, "imported")
            gstate = json.loads((codex_home / ".codex-global-state.json").read_text(encoding="utf-8"))
            assign = gstate["thread-project-assignments"].get(res_cdx[0].target_id)
            self.assertIsNotNone(assign)
            cdx_pid = assign["projectId"]
            self.assertIn(cdx_pid, gstate["project-order"])
            self.assertEqual(gstate["local-projects"][cdx_pid]["rootPaths"], [real_hyphen_proj])
            self.assertNotIn(res_cdx[0].target_id, gstate["projectless-thread-ids"])

            # Origin fallback: rewrite rollout session_meta cwd to transient /.codex/worktrees/ -> loader recovers real_hyphen_proj
            rollout_p = Path(res_cdx[0].detail)
            rl_lines = [json.loads(ln) for ln in rollout_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
            rl_lines[0]["payload"]["cwd"] = "/Users/manankpatni/.codex/worktrees/aaaa/tmp"
            rollout_p.write_text("\n".join(json.dumps(r) for r in rl_lines) + "\n", encoding="utf-8")
            loaded_cdx = codex.load_sessions(LoadOptions(source=codex_home / "sessions"))
            self.assertEqual(len(loaded_cdx), 1)
            self.assertEqual(loaded_cdx[0].cwd, real_hyphen_proj)

            # 5. Cursor / Grok daemon origin fallback reads execConfig from data.sqlite when meta.json omits workspacePaths
            grok_dir = root / "grok_daemon"
            cursor = get_adapter("cursor")
            res_cur = cursor.import_sessions(loaded_cl, ImportOptions(target=grok_dir, backup=False))
            self.assertEqual(res_cur[0].status, "imported")
            meta_file = grok_dir / "sessions" / res_cur[0].target_id / "meta.json"
            meta_obj = json.loads(meta_file.read_text(encoding="utf-8"))
            meta_obj.pop("workspacePaths", None)
            meta_file.write_text(json.dumps(meta_obj), encoding="utf-8")
            loaded_cur = cursor.load_sessions(LoadOptions(source=grok_dir))
            self.assertEqual(len(loaded_cur), 1)
            self.assertEqual(loaded_cur[0].cwd, real_hyphen_proj)

    def test_delete_sessions_across_all_six_harnesses(self) -> None:
        from sessions_bridge.adapters.antigravity import (
            _pb_extract_first_string_payload,
            _pb_read_fields,
        )

        sample = _sample_session(source_harness="codex", sid="del-test-0001")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trash = root / "trash"

            # 1. Claude Code: import -> sibling <sid>/ dir -> dry_run -> trash delete -> verify index & sibling cleaned
            claude_home = root / "claude"
            claude = get_adapter("claude")
            claude.import_sessions([sample], ImportOptions(target=claude_home, backup=False))
            loaded = claude.load_sessions(LoadOptions(source=claude_home / "projects"))
            self.assertEqual(len(loaded), 1)
            cl_sid = loaded[0].session_id
            cl_jsonl = Path(loaded[0].source_files[0].file_path)
            cl_sib_dir = cl_jsonl.parent / cl_sid
            (cl_sib_dir / "subagents").mkdir(parents=True)
            (cl_sib_dir / "custom-title.json").write_text('{"title":"Custom"}\n', encoding="utf-8")
            (cl_sib_dir / "subagents" / "agent-1.jsonl").write_text("{}\n", encoding="utf-8")

            dry = claude.delete_sessions(loaded, DeleteOptions(target=claude_home, dry_run=True, trash_dir=trash))
            self.assertEqual(dry[0].status, "dry_run")
            self.assertIn(str(cl_jsonl), dry[0].removed_paths)
            self.assertIn(str(cl_sib_dir), dry[0].removed_paths)
            self.assertEqual(len(claude.load_sessions(LoadOptions(source=claude_home / "projects"))), 1)

            deleted = claude.delete_sessions(loaded, DeleteOptions(target=claude_home, backup=False, trash_dir=trash))
            self.assertEqual(deleted[0].status, "trashed")
            self.assertFalse(cl_jsonl.exists())
            self.assertFalse(cl_sib_dir.exists())
            self.assertEqual(len(claude.load_sessions(LoadOptions(source=claude_home / "projects"))), 0)
            self.assertTrue((trash / cl_jsonl.name).exists())
            self.assertTrue((trash / cl_sid).is_dir())
            # Verify sessions-index.json cleaned
            idx_files = list((claude_home / "projects").rglob("sessions-index.json"))
            self.assertTrue(idx_files)
            idx_data = json.loads(idx_files[0].read_text(encoding="utf-8"))
            self.assertEqual(idx_data["entries"], [])
            # Deleting again reports not_found
            again = claude.delete_sessions(loaded, DeleteOptions(target=claude_home, backup=False, trash_dir=trash))
            self.assertEqual(again[0].status, "not_found")

            # 2. Codex: import -> dry_run -> trash delete -> verify index, global state & removed_paths (no sqlite DB)
            codex_home = root / "codex"
            codex = get_adapter("codex")
            codex.import_sessions([sample], ImportOptions(target=codex_home, backup=False))
            loaded_cdx = codex.load_sessions(LoadOptions(source=codex_home / "sessions"))
            self.assertEqual(len(loaded_cdx), 1)
            cdx_sid = loaded_cdx[0].session_id
            cdx_state_db = codex_home / "state_5.sqlite"
            cdx_conn = sqlite3.connect(str(cdx_state_db))
            cdx_conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
            cdx_conn.execute("INSERT INTO threads (id) VALUES (?)", (cdx_sid,))
            cdx_conn.commit()
            cdx_conn.close()
            dry_cdx = codex.delete_sessions(loaded_cdx, DeleteOptions(target=codex_home, dry_run=True, trash_dir=trash))
            self.assertEqual(dry_cdx[0].status, "dry_run")
            self.assertNotIn(str(cdx_state_db), dry_cdx[0].removed_paths)
            res_cdx = codex.delete_sessions(loaded_cdx, DeleteOptions(target=codex_home, backup=False, trash_dir=trash))
            self.assertEqual(res_cdx[0].status, "trashed")
            self.assertNotIn(str(cdx_state_db), res_cdx[0].removed_paths)
            self.assertEqual(len(codex.load_sessions(LoadOptions(source=codex_home / "sessions"))), 0)
            idx_text = (codex_home / "session_index.jsonl").read_text(encoding="utf-8").strip()
            self.assertEqual(idx_text, "")
            cdx_conn = sqlite3.connect(str(cdx_state_db))
            self.assertEqual(cdx_conn.execute("SELECT COUNT(*) FROM threads WHERE id = ?", (cdx_sid,)).fetchone()[0], 0)
            cdx_conn.close()

            # 3. Cursor & Grok Build daemon: import -> trash delete -> verify data.sqlite execConfig cleaned & backed up
            cursor_dir = root / "cursor_projects"
            cursor = get_adapter("cursor")
            cursor.import_sessions([sample], ImportOptions(target=cursor_dir, backup=False))
            loaded_cur = cursor.load_sessions(LoadOptions(source=cursor_dir))
            self.assertEqual(len(loaded_cur), 1)
            res_cur = cursor.delete_sessions(loaded_cur, DeleteOptions(target=cursor_dir, backup=False, trash_dir=trash))
            self.assertEqual(res_cur[0].status, "trashed")
            self.assertEqual(len(cursor.load_sessions(LoadOptions(source=cursor_dir))), 0)

            grok_dir = root / "grok_daemon"
            cursor.import_sessions([sample], ImportOptions(target=grok_dir, backup=False))
            loaded_grok = cursor.load_sessions(LoadOptions(source=grok_dir))
            self.assertEqual(len(loaded_grok), 1)
            grok_sid = loaded_grok[0].session_id
            grok_data_db = grok_dir / "data.sqlite"
            self.assertTrue(grok_data_db.exists())
            gconn = sqlite3.connect(str(grok_data_db))
            self.assertEqual(
                gconn.execute(
                    "SELECT COUNT(*) FROM ItemTable WHERE key = ?",
                    (f"agentHostDaemon:execConfig:{grok_sid}",),
                ).fetchone()[0],
                1,
            )
            gconn.close()
            res_grok = cursor.delete_sessions(loaded_grok, DeleteOptions(target=grok_dir, backup=True, trash_dir=trash))
            self.assertEqual(res_grok[0].status, "trashed")
            self.assertEqual(len(cursor.load_sessions(LoadOptions(source=grok_dir))), 0)
            self.assertTrue(list(grok_dir.glob("data.sqlite.bak-*")))
            gconn = sqlite3.connect(str(grok_data_db))
            self.assertEqual(
                gconn.execute(
                    "SELECT COUNT(*) FROM ItemTable WHERE key = ?",
                    (f"agentHostDaemon:execConfig:{grok_sid}",),
                ).fetchone()[0],
                0,
            )
            gconn.close()

            # 4. Antigravity: seed conversations_fts + import -> trash delete -> verify brain/conv, summary, conversations_fts, conversation_parents & pb tombstone
            ag_root = root / "antigravity"
            ag_root.mkdir(parents=True, exist_ok=True)
            ag_sdb = ag_root / "conversation_summaries.db"
            aconn = sqlite3.connect(str(ag_sdb))
            aconn.executescript(
                """
                CREATE VIRTUAL TABLE conversations_fts USING fts5(
                    conversation_id UNINDEXED, chunk_index UNINDEXED, chunk_first_step UNINDEXED,
                    chunk_last_step UNINDEXED, last_modified_time UNINDEXED, step_count UNINDEXED,
                    last_step_created_at UNINDEXED, archived UNINDEXED,
                    user_step_byte_offsets UNINDEXED, agent_step_byte_offsets UNINDEXED,
                    title, workspace, project, user_body, agent_body
                );
                CREATE TABLE conversation_parents (conversation_id TEXT, parent_id TEXT);
                """
            )
            aconn.close()
            ag = get_adapter("antigravity")
            ag.import_sessions([sample], ImportOptions(target=ag_root, backup=False))
            loaded_ag = ag.load_sessions(LoadOptions(source=ag_root))
            self.assertEqual(len(loaded_ag), 1)
            cid = loaded_ag[0].session_id
            aconn = sqlite3.connect(str(ag_sdb))
            aconn.execute("INSERT INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)", (cid, "parent-1"))
            aconn.execute("INSERT INTO conversation_parents (conversation_id, parent_id) VALUES (?, ?)", ("child-1", cid))
            aconn.commit()
            self.assertGreaterEqual(
                aconn.execute("SELECT COUNT(*) FROM conversations_fts WHERE conversation_id = ?", (cid,)).fetchone()[0],
                1,
            )
            aconn.close()

            dry_ag = ag.delete_sessions(loaded_ag, DeleteOptions(target=ag_root, dry_run=True, trash_dir=trash))
            self.assertEqual(dry_ag[0].status, "dry_run")
            self.assertNotIn(str(ag_sdb), dry_ag[0].removed_paths)
            res_ag = ag.delete_sessions(loaded_ag, DeleteOptions(target=ag_root, backup=False, trash_dir=trash))
            self.assertEqual(res_ag[0].status, "trashed")
            self.assertNotIn(str(ag_sdb), res_ag[0].removed_paths)
            self.assertEqual(len(ag.load_sessions(LoadOptions(source=ag_root))), 0)
            self.assertFalse((ag_root / "brain" / cid).exists())
            aconn = sqlite3.connect(str(ag_sdb))
            self.assertEqual(
                aconn.execute("SELECT COUNT(*) FROM conversation_summaries WHERE conversation_id = ?", (cid,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                aconn.execute("SELECT COUNT(*) FROM conversations_fts WHERE conversation_id = ?", (cid,)).fetchone()[0],
                0,
            )
            self.assertEqual(
                aconn.execute(
                    "SELECT COUNT(*) FROM conversation_parents WHERE conversation_id = ? OR parent_id = ?",
                    (cid, cid),
                ).fetchone()[0],
                0,
            )
            aconn.close()
            pb_fields = _pb_read_fields((ag_root / "agyhub_summaries_proto.pb").read_bytes())
            active_cids = [_pb_extract_first_string_payload(c) for fn, wt, c in pb_fields if fn == 1 and wt == 2]
            tomb_cids = [_pb_extract_first_string_payload(c) for fn, wt, c in pb_fields if fn == 2 and wt == 2]
            self.assertNotIn(cid, active_cids)
            self.assertIn(cid, tomb_cids)

            # 5. OpenCode (SQLite): import -> backup + delete -> verify rows, event_sequence gone, backup exists & removed_paths excludes DB
            oc_dir = root / "opencode"
            oc_db = oc_dir / "opencode.db"
            oc = get_adapter("opencode")
            oc.import_sessions([sample], ImportOptions(target=oc_db, backup=False))
            loaded_oc = oc.load_sessions(LoadOptions(source=oc_db))
            self.assertEqual(len(loaded_oc), 1)
            oc_sid = loaded_oc[0].session_id
            oconn = sqlite3.connect(str(oc_db))
            self.assertEqual(
                oconn.execute("SELECT COUNT(*) FROM event_sequence WHERE aggregate_id = ?", (oc_sid,)).fetchone()[0],
                1,
            )
            oconn.close()
            res_oc = oc.delete_sessions(loaded_oc, DeleteOptions(target=oc_db, backup=True, trash_dir=trash))
            self.assertEqual(res_oc[0].status, "deleted")
            self.assertEqual(res_oc[0].removed_paths, [])
            self.assertIn(str(oc_db), res_oc[0].detail)
            self.assertEqual(len(oc.load_sessions(LoadOptions(source=oc_db))), 0)
            self.assertTrue(list(oc_dir.glob("opencode.db.bak-*")))
            oconn = sqlite3.connect(str(oc_db))
            self.assertEqual(
                oconn.execute("SELECT COUNT(*) FROM event_sequence WHERE aggregate_id = ?", (oc_sid,)).fetchone()[0],
                0,
            )
            oconn.close()

            # 6. T3 Code (SQLite): build minimal schema -> import -> backup + delete -> verify gone & removed_paths excludes DB
            t3_dir = root / "t3"
            t3_dir.mkdir(parents=True)
            t3_db = t3_dir / "statev2.sqlite"
            conn = sqlite3.connect(str(t3_db))
            conn.executescript(
                """
                CREATE TABLE projection_projects (
                    project_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    workspace_root TEXT NOT NULL,
                    scripts_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT
                );
                CREATE TABLE orchestration_v2_projection_threads (
                    thread_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    default_provider TEXT NOT NULL,
                    runtime_mode TEXT NOT NULL,
                    interaction_mode TEXT NOT NULL,
                    active_provider_thread_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    archived_at TEXT,
                    deleted_at TEXT,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_messages (
                    message_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    run_id TEXT,
                    node_id TEXT,
                    role TEXT NOT NULL,
                    streaming INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_turn_items (
                    turn_item_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    run_id TEXT,
                    node_id TEXT,
                    provider_thread_id TEXT,
                    provider_turn_id TEXT,
                    parent_item_id TEXT,
                    ordinal INTEGER NOT NULL DEFAULT 0,
                    type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_thread_item_counts (
                    thread_id TEXT PRIMARY KEY,
                    item_count INTEGER NOT NULL
                );
                CREATE TABLE orchestration_v2_projection_turn_item_counts (
                    thread_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    item_count INTEGER NOT NULL,
                    PRIMARY KEY (thread_id, turn_id)
                );
                """
            )
            conn.close()
            t3 = get_adapter("t3")
            t3.import_sessions([sample], ImportOptions(target=t3_db, backup=False))
            loaded_t3 = t3.load_sessions(LoadOptions(source=t3_db))
            self.assertEqual(len(loaded_t3), 1)
            dry_t3 = t3.delete_sessions(loaded_t3, DeleteOptions(target=t3_db, dry_run=True))
            self.assertEqual(dry_t3[0].removed_paths, [])
            self.assertIn(str(t3_db), dry_t3[0].detail)
            res_t3 = t3.delete_sessions(loaded_t3, DeleteOptions(target=t3_db, backup=True))
            self.assertEqual(res_t3[0].status, "deleted")
            self.assertEqual(res_t3[0].removed_paths, [])
            self.assertEqual(len(t3.load_sessions(LoadOptions(source=t3_db))), 0)
            self.assertTrue(list(t3_dir.glob("statev2.sqlite.bak-*")))

    def test_delete_error_reporting_and_single_file_source(self) -> None:
        import contextlib
        import io
        from unittest import mock

        sample = _sample_session(source_harness="codex", sid="del-err-0001")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trash = root / "trash"

            # 1. Locked/failing SQLite DB returns status="error" instead of crashing or silently succeeding
            oc_db = root / "opencode" / "opencode.db"
            oc = get_adapter("opencode")
            oc.import_sessions([sample], ImportOptions(target=oc_db, backup=False))
            loaded_oc = oc.load_sessions(LoadOptions(source=oc_db))
            self.assertEqual(len(loaded_oc), 1)

            real_connect = sqlite3.connect

            def _fail_write_connect(target, *args, **kwargs):
                if "?mode=ro" not in str(target):
                    raise sqlite3.OperationalError("database is locked")
                return real_connect(target, *args, **kwargs)

            with mock.patch("sessions_bridge.adapters.other.sqlite3.connect", side_effect=_fail_write_connect):
                res_oc = oc.delete_sessions(loaded_oc, DeleteOptions(target=oc_db, backup=False, trash_dir=trash))
            self.assertEqual(res_oc[0].status, "error")
            self.assertIn("database is locked", res_oc[0].error or "")

            # Verify CLI exits non-zero (1) when delete results contain status="error"
            stdout_buf = io.StringIO()
            with (
                mock.patch("sessions_bridge.adapters.other.sqlite3.connect", side_effect=_fail_write_connect),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = cli_main(
                    [
                        "delete",
                        "--from",
                        "opencode",
                        "--source",
                        str(oc_db),
                        "--session-id",
                        loaded_oc[0].session_id,
                        "--yes",
                        "--no-backup",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 1)
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(payload["summary"].get("error"), 1)

            # 2. Grok data.sqlite cleanup error surfaces as status="error" instead of silent success
            grok_dir = root / "grok_err"
            cursor = get_adapter("cursor")
            cursor.import_sessions([sample], ImportOptions(target=grok_dir, backup=False))
            loaded_grok = cursor.load_sessions(LoadOptions(source=grok_dir))
            with mock.patch(
                "sessions_bridge.adapters.cursor.sqlite3.connect",
                side_effect=sqlite3.OperationalError("database is locked"),
            ):
                res_grok = cursor.delete_sessions(loaded_grok, DeleteOptions(target=grok_dir, backup=False, trash_dir=trash))
            self.assertEqual(res_grok[0].status, "error")
            self.assertIn("data.sqlite", res_grok[0].error or "")

            # 3. Antigravity conversation_summaries.db cleanup error surfaces as status="error"
            ag_root = root / "ag_err"
            ag = get_adapter("antigravity")
            ag.import_sessions([sample], ImportOptions(target=ag_root, backup=False))
            loaded_ag = ag.load_sessions(LoadOptions(source=ag_root))
            with mock.patch("sessions_bridge.adapters.antigravity.sqlite3.connect", side_effect=_fail_write_connect):
                res_ag = ag.delete_sessions(loaded_ag, DeleteOptions(target=ag_root, backup=False, trash_dir=trash))
            self.assertEqual(res_ag[0].status, "error")
            self.assertIn("conversation_summaries.db", res_ag[0].error or "")

            # 4. T3 SQLite write error returns status="error" instead of raising mid-batch
            t3_db = root / "t3_err" / "statev2.sqlite"
            t3_db.parent.mkdir(parents=True)
            t3_db.write_bytes(b"")
            t3 = get_adapter("t3")
            with mock.patch(
                "sessions_bridge.adapters.t3.sqlite3.connect",
                side_effect=sqlite3.OperationalError("database is locked"),
            ):
                res_t3 = t3.delete_sessions([sample], DeleteOptions(target=t3_db, backup=False))
            self.assertEqual(res_t3[0].status, "error")
            self.assertIn("database is locked", res_t3[0].error or "")

            # 5. CLI --source pointing to a single .jsonl file deletes cleanly without treating the file as a dir root
            claude_home = root / "claude_single_file"
            claude = get_adapter("claude")
            claude.import_sessions([sample], ImportOptions(target=claude_home, backup=False))
            loaded_cl = claude.load_sessions(LoadOptions(source=claude_home / "projects"))
            single_file = Path(loaded_cl[0].source_files[0].file_path)
            self.assertTrue(single_file.is_file())
            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                rc = cli_main(
                    [
                        "delete",
                        "--from",
                        "claude",
                        "--source",
                        str(single_file),
                        "--yes",
                        "--permanent",
                        "--no-backup",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertFalse(single_file.exists())

    def test_delete_cli_guardrails_and_permanent_flag(self) -> None:
        import contextlib
        import io

        sample = _sample_session(source_harness="codex", sid="del-cli-0001")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claude_home = root / "claude"
            claude = get_adapter("claude")
            claude.import_sessions([sample], ImportOptions(target=claude_home, backup=False))
            loaded = claude.load_sessions(LoadOptions(source=claude_home / "projects"))
            self.assertEqual(len(loaded), 1)
            sid = loaded[0].session_id

            # 1. Refuses without filter (even with --yes)
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                rc = cli_main(["delete", "--from", "claude", "--yes"])
            self.assertEqual(rc, 2)

            # 2. Refuses non-interactive --json without --yes
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                rc = cli_main(
                    ["delete", "--from", "claude", "--source", str(claude_home / "projects"), "--session-id", sid, "--json"]
                )
            self.assertEqual(rc, 2)

            # 3. --dry-run succeeds without deleting
            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                rc = cli_main(
                    [
                        "delete",
                        "--from",
                        "claude",
                        "--source",
                        str(claude_home / "projects"),
                        "--session-id",
                        sid,
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(payload["summary"].get("dry_run"), 1)
            self.assertEqual(len(claude.load_sessions(LoadOptions(source=claude_home / "projects"))), 1)

            # 4. --yes --permanent deletes permanently
            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                rc = cli_main(
                    [
                        "delete",
                        "--from",
                        "claude",
                        "--source",
                        str(claude_home / "projects"),
                        "--session-id",
                        sid,
                        "--yes",
                        "--permanent",
                        "--no-backup",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(payload["summary"].get("deleted"), 1)
            self.assertEqual(len(claude.load_sessions(LoadOptions(source=claude_home / "projects"))), 0)


if __name__ == "__main__":
    unittest.main()
