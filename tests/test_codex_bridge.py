from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from codex_bridge.codex_parser import discover_session_files, parse_codex_files, strip_codex_boilerplate
from codex_bridge.exporters import export_sessions, parse_exported_chat
from codex_bridge.import_agy import import_sessions_to_agy
from codex_bridge.import_t3 import import_sessions_to_t3


SAMPLE_RECORDS = [
    {
        "timestamp": "2026-11-10T10:00:00.000Z",
        "ordinal": "1",
        "type": "session_meta",
        "payload": {
            "id": "01a11111-2222-7333-8444-555555555555",
            "session_id": "01a11111-2222-7333-8444-555555555555",
            "timestamp": "2026-11-10T10:00:00.000Z",
            "cwd": "/tmp/demo-project",
            "model_provider": "openai",
            "originator": "codex_cli_rs",
            "cli_version": "0.1.0",
        },
    },
    {
        "timestamp": "2026-11-10T10:00:01.000Z",
        "ordinal": "2",
        "type": "turn_context",
        "payload": {"model": "gpt-5.6-sol", "cwd": "/tmp/demo-project"},
    },
    {
        "timestamp": "2026-11-10T10:00:02.000Z",
        "ordinal": "3",
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": (
                        "<environment_context>\n  <cwd>/tmp/demo-project</cwd>\n</environment_context>\n\n"
                        "How do I export Codex chats?"
                    ),
                }
            ],
        },
    },
    {
        "timestamp": "2026-11-10T10:00:03.000Z",
        "ordinal": "4",
        "type": "response_item",
        "payload": {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": "call_1",
            "input": "ls -la",
        },
    },
    {
        "timestamp": "2026-11-10T10:00:04.000Z",
        "ordinal": "5",
        "type": "response_item",
        "payload": {
            "type": "custom_tool_call_output",
            "call_id": "call_1",
            "output": [{"type": "input_text", "text": "README.md"}],
        },
    },
    {
        "timestamp": "2026-11-10T10:00:05.000Z",
        "ordinal": "6",
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Run the export script with `--format both`."}],
        },
    },
]


class CodexBridgeTests(unittest.TestCase):
    def test_strip_boilerplate(self) -> None:
        raw = "<environment_context><cwd>/x</cwd></environment_context>\n\nActual question"
        self.assertEqual(strip_codex_boilerplate(raw), "Actual question")

    def test_parse_zst_and_export_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sess_dir = root / "sessions" / "2026" / "11" / "10"
            sess_dir.mkdir(parents=True)
            jsonl_path = sess_dir / "rollout-2026-11-10T10-00-00-01a11111-2222-7333-8444-555555555555.jsonl"
            jsonl_path.write_text("\n".join(json.dumps(r) for r in SAMPLE_RECORDS) + "\n", encoding="utf-8")

            zst_path = Path(str(jsonl_path) + ".zst")
            subprocess.run(["zstd", "-q", "-f", str(jsonl_path), "-o", str(zst_path)], check=True)
            jsonl_path.unlink()

            files = discover_session_files(root / "sessions")
            self.assertEqual(files, [zst_path])

            sessions = parse_codex_files(files, include_tools=True)
            self.assertEqual(len(sessions), 1)
            s = sessions[0]
            self.assertEqual(s.session_id, "01a11111-2222-7333-8444-555555555555")
            self.assertEqual(s.title, "How do I export Codex chats?")
            self.assertEqual(s.model, "gpt-5.6-sol")
            self.assertEqual(len(s.messages), 2)
            self.assertEqual(len(s.messages[1].tools), 2)

            out_dir = root / "exports"
            exported = export_sessions(sessions, out_dir, fmt="all")
            self.assertEqual(len(exported), 1)
            md_file = next(Path(p) for p in exported[0]["files"] if p.endswith(".md"))
            txt_file = next(Path(p) for p in exported[0]["files"] if p.endswith(".txt"))
            json_file = next(Path(p) for p in exported[0]["files"] if p.endswith(".json"))

            self.assertTrue((out_dir / "INDEX.md").exists())
            self.assertTrue((out_dir / "manifest.json").exists())

            for f in (md_file, txt_file, json_file):
                reparsed = parse_exported_chat(f)
                self.assertEqual(reparsed.session_id, s.session_id)
                self.assertEqual(len(reparsed.messages), 2)
                self.assertEqual(reparsed.messages[0].role, "user")
                self.assertIn("How do I export Codex chats?", reparsed.messages[0].text)
                self.assertEqual(reparsed.messages[1].role, "assistant")
                self.assertIn("--format both", reparsed.messages[1].text)

            # Test Antigravity bundle import
            agy_dir = root / "agy_bundle"
            agy_res = import_sessions_to_agy(sessions, mode="bundle", bundle_dir=agy_dir)
            self.assertEqual(agy_res[0].status, "bundled")
            self.assertTrue(Path(agy_res[0].output_file).exists())

    def test_import_into_real_t3_schema_copy(self) -> None:
        real_t3 = Path.home() / ".t3" / "userdata" / "statev2.sqlite"
        if not real_t3.exists():
            self.skipTest("Real T3 statev2.sqlite not present")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_db = Path(tmp) / "statev2.sqlite"
            src = sqlite3.connect(f"file:{real_t3}?mode=ro", uri=True)
            dst = sqlite3.connect(str(tmp_db))
            src.backup(dst)
            dst.close()
            src.close()

            # Build synthetic session
            jsonl = Path(tmp) / "rollout.jsonl"
            jsonl.write_text("\n".join(json.dumps(r) for r in SAMPLE_RECORDS) + "\n", encoding="utf-8")
            sessions = parse_codex_files([jsonl])

            res = import_sessions_to_t3(sessions, db_path=tmp_db, backup=False)
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0].status, "imported")

            conn = sqlite3.connect(str(tmp_db))
            tid = "import:codex:01a11111-2222-7333-8444-555555555555"
            self.assertEqual(
                conn.execute("SELECT count(*) FROM orchestration_v2_projection_threads WHERE thread_id=?", (tid,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM orchestration_v2_projection_messages WHERE thread_id=?", (tid,)).fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM orchestration_v2_projection_turn_items WHERE thread_id=?", (tid,)).fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT item_count FROM orchestration_v2_projection_thread_item_counts WHERE thread_id=?", (tid,)).fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT item_count FROM orchestration_v2_projection_turn_item_counts WHERE thread_id=?", (tid,)).fetchone()[0],
                2,
            )
            # Verify FTS5 trigger indexed the messages automatically
            fts_hits = conn.execute(
                "SELECT count(*) FROM orchestration_v2_message_search WHERE orchestration_v2_message_search MATCH 'Codex'"
            ).fetchone()[0]
            self.assertGreaterEqual(fts_hits, 1)

            # Skip existing on second run, overwrite on overwrite=True
            res2 = import_sessions_to_t3(sessions, db_path=tmp_db, backup=False)
            self.assertEqual(res2[0].status, "skipped_existing")
            res3 = import_sessions_to_t3(sessions, db_path=tmp_db, overwrite=True, backup=False)
            self.assertEqual(res3[0].status, "overwritten")
            conn.close()


if __name__ == "__main__":
    unittest.main()
