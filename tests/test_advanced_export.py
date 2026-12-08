from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path


class AdvancedExportTests(unittest.TestCase):
    def test_parse_date_range_to_unix_validates_and_converts_utc_bounds(self) -> None:
        from tme3bot.worker.advanced_export import parse_date_range_to_unix

        start_ts, end_ts = parse_date_range_to_unix("2023-08-08", "2023-08-08")
        self.assertEqual(start_ts, 1691452800)
        self.assertEqual(end_ts, 1691539199)

        with self.assertRaises(ValueError):
            parse_date_range_to_unix("2024-05-10", "2024-05-01")

        with self.assertRaises(ValueError):
            parse_date_range_to_unix("invalid-date", None)

    def test_build_post_artifact_filename_uses_label_post_id_and_sanitized_caption(self) -> None:
        from tme3bot.worker.advanced_export import build_post_artifact_filename

        self.assertEqual(
            build_post_artifact_filename("Premium", 3552, "Dina Omek\nBK2240"),
            "Premium_3552_Dina_Omek.json",
        )
        self.assertEqual(
            build_post_artifact_filename("Premium", 3552, "  /bad:*?chars\\  \nline2"),
            "Premium_3552_bad_chars.json",
        )
        self.assertEqual(
            build_post_artifact_filename("Premium", 3552, ""),
            "Premium_3552.json",
        )
        self.assertEqual(
            build_post_artifact_filename("Premium", 3552, "Dina Omek", suffix="_post"),
            "Premium_3552_Dina_Omek_post.json",
        )

    def test_extract_exact_media_message_preserves_size_and_strips_raw(self) -> None:
        from tme3bot.worker.advanced_export import extract_exact_media_message

        raw_msg = {
            "id": 112523,
            "type": "message",
            "file": "clip.mp4",
            "date": 1700000000,
            "raw": {
                "Media": {
                    "Document": {"Size": 12345678},
                }
            },
        }
        cleaned = extract_exact_media_message(raw_msg)
        self.assertNotIn("raw", cleaned)
        self.assertEqual(cleaned["size"], 12345678)
        self.assertEqual(cleaned["file"], "clip.mp4")

    def test_split_messages_by_date_groups_media_and_skips_empty_dates(self) -> None:
        from tme3bot.worker.advanced_export import split_messages_by_date

        messages = [
            {"id": 1, "date": 1691452810, "file": "a.jpg", "size": 100},  # 2023-08-08
            {"id": 2, "date": 1691452900, "text": "no media"},           # 2023-08-08 (no media)
            {"id": 3, "date": 1691539210, "text": "only text"},          # 2023-08-09 (no media -> skip)
            {"id": 4, "date": 1691625610, "file": "b.mp4", "size": 500}, # 2023-08-10
        ]
        grouped = split_messages_by_date(messages, date_from="2023-08-08", date_to="2023-08-10")
        self.assertEqual(list(grouped.keys()), ["2023-08-08", "2023-08-10"])
        self.assertEqual(len(grouped["2023-08-08"]), 1)
        self.assertEqual(grouped["2023-08-08"][0]["id"], 1)
        self.assertEqual(len(grouped["2023-08-10"]), 1)

    def test_write_tdl_export_json_writes_valid_structure(self) -> None:
        from tme3bot.worker.advanced_export import write_tdl_export_json

        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir) / "Premium_3552_Dina_Omek.json"
            write_tdl_export_json(out, 3251564415, [{"id": 112519, "file": "a.jpg", "size": 42}])
            parsed = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(parsed["id"], 3251564415)
            self.assertEqual(len(parsed["messages"]), 1)


if __name__ == "__main__":
    unittest.main()
