"""Verify SPAWN pattern matching and transcript Reader children extraction (#244)."""

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from collect import transcript_formats, transcript_reader


class SpawnPatternTest(unittest.TestCase):
    def test_matches_herdr_started_and_hc_run_without_tuple_unpacking(self):
        lines = [
            "herdr agent start orc-x1",
            "started: name=orc-r2 agent=claude account=none model=m-test",
            "started:\t  name=orc-t3 agent=codex",
            "hc run --cwd /tmp/demo --name orc-f4 -- claude --model sonnet",
            "hc run --name=orc-m5 --cwd /tmp/demo -- codex",
        ]
        for expected, line in zip(("orc-x1", "orc-r2", "orc-t3", "orc-f4", "orc-m5"), lines):
            with self.subTest(line=line):
                matches = transcript_formats.SPAWN.findall(line)
                self.assertEqual(matches, [expected])
                self.assertTrue(all(isinstance(item, str) for item in matches))

    def test_multiple_spawns_on_single_line_stay_flat_strings(self):
        line = "hc run --cwd /tmp/a --name orc-a1 && hc run --cwd /tmp/b --name=orc-b2"
        self.assertEqual(transcript_formats.SPAWN.findall(line), ["orc-a1", "orc-b2"])

    def test_rejects_multiline_invalid_flag_or_overlong_names(self):
        bad_lines = [
            "hc run --cwd /tmp/demo\n--name orc-x9",
            "hc run --cwd /tmp/demo --name",
            "hc run --cwd /tmp/demo --hostname orc-x9",
            "started: name=UpperCase",
            "started: name=" + "a" * 33,
            "hc run --name=" + "b" * 33 + "-tail",
            "started: name=orc-x1_prefix" + "z" * 25,
        ]
        for line in bad_lines:
            with self.subTest(line=line):
                self.assertEqual(transcript_formats.SPAWN.findall(line), [])


class TranscriptReaderSpawnTest(unittest.TestCase):
    def test_reader_extracts_unique_children_in_order(self):
        records = [
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "herdr agent start orc-x1"}]}},
            {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "started: name=orc-r2 agent=claude"}]}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "hc run --cwd /tmp/wt --name orc-t3 -- claude"}]}},
            {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "hc run --name=orc-r2 && started: name=orc-f4"}]}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lead.jsonl"
            path.write_text("".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8")
            reader = transcript_reader.Reader()
            _, children = reader.read(path, "claude")
            self.assertEqual(children, ["orc-x1", "orc-r2", "orc-t3", "orc-f4"])

    def test_reader_handles_non_jsonl_line_and_tuple_pattern_defensively(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lead.jsonl"
            path.write_text(
                "not json: hc run --cwd /tmp/wt --name=orc-x8\n"
                + json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "started: name=orc-m9"}]}})
                + "\n",
                encoding="utf-8",
            )
            reader = transcript_reader.Reader()
            _, children = reader.read(path, "claude")
            self.assertEqual(children, ["orc-x8", "orc-m9"])

    def test_reader_handles_multi_group_spawn_tuples_safely(self):
        multi_group = re.compile(r"(orc-a1)|(orc-b2)")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lead.jsonl"
            path.write_text("orc-a1 then orc-b2\n", encoding="utf-8")
            with mock.patch.object(transcript_reader, "SPAWN", multi_group):
                reader = transcript_reader.Reader()
                _, children = reader.read(path, "claude")
            self.assertEqual(children, ["orc-a1", "orc-b2"])


if __name__ == "__main__":
    unittest.main()
