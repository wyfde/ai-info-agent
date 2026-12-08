from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ai_job_intel.usage import (
    UsageTracker,
    estimate_cost,
    extract_usage,
    load_usage_entries,
    summarize_entries,
)


class UsageExtractionTests(unittest.TestCase):
    def test_extract_openai_style(self) -> None:
        usage = {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
            "prompt_tokens_details": {"cached_tokens": 64},
        }
        self.assertEqual(
            extract_usage(usage),
            {"prompt": 100, "completion": 20, "total": 120, "cached": 64},
        )

    def test_extract_deepseek_cache_fields(self) -> None:
        usage = {"prompt_tokens": 200, "completion_tokens": 10, "prompt_cache_hit_tokens": 150}
        result = extract_usage(usage)
        self.assertEqual(result["cached"], 150)
        self.assertEqual(result["total"], 210)

    def test_extract_missing_usage(self) -> None:
        self.assertEqual(extract_usage(None), {"prompt": 0, "completion": 0, "total": 0, "cached": 0})


class CostTests(unittest.TestCase):
    def test_no_prices_returns_none(self) -> None:
        self.assertIsNone(estimate_cost(1000, 0, 100))

    def test_cost_splits_cached_and_uncached(self) -> None:
        prices = {"input_per_1m": 2.0, "input_cached_per_1m": 0.5, "output_per_1m": 8.0}
        # 未缓存 400 + 缓存 600 + 输出 500
        cost = estimate_cost(1000, 600, 500, prices)
        self.assertAlmostEqual(cost, 400 / 1e6 * 2.0 + 600 / 1e6 * 0.5 + 500 / 1e6 * 8.0, places=9)


class TrackerTests(unittest.TestCase):
    def test_record_accumulates_and_writes_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "usage.log"
            tracker = UsageTracker(model="deepseek-chat", log_path=log_path)
            tracker.record({"id": "r1", "model": "deepseek-chat", "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
            tracker.record({"id": "r2", "model": "deepseek-chat", "usage": {"prompt_tokens": 20, "completion_tokens": 7}})

            summary = tracker.summary()
            self.assertEqual(summary["calls"], 2)
            self.assertEqual(summary["prompt_tokens"], 30)
            self.assertEqual(summary["completion_tokens"], 12)
            self.assertEqual(summary["total_tokens"], 42)
            self.assertIsNone(summary["cost"])

            lines = log_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0])["request_id"], "r1")

    def test_render_summary_without_prices(self) -> None:
        tracker = UsageTracker()
        tracker.record({"usage": {"prompt_tokens": 3, "completion_tokens": 1}})
        text = tracker.render_summary()
        self.assertIn("未配置单价", text)

    def test_bad_jsonl_lines_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "usage.log"
            log_path.write_text(
                '{"time": "2026-12-08T10:00:00+08:00", "prompt_tokens": 5}\nnot json\n',
                encoding="utf-8",
            )
            entries = load_usage_entries(log_path)
            self.assertEqual(len(entries), 1)
            report = summarize_entries(entries)
            self.assertEqual(report["days"][0]["date"], "2026-12-08")
            self.assertEqual(report["days"][0]["calls"], 1)


if __name__ == "__main__":
    unittest.main()
