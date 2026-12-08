from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ai_job_intel.diagnostics import (
    OUTCOME_DEGRADED,
    OUTCOME_EMPTY,
    OUTCOME_FAILED,
    OUTCOME_OK,
    STAGE_DEGRADED,
    STAGE_EMPTY,
    STAGE_ERROR,
    RunRecorder,
    classify_error,
    derive_outcome,
    read_manifest,
    render_status_footer,
    strip_status_footer,
)
from ai_job_intel.llm import LLMError


class ClassifyTests(unittest.TestCase):
    def test_llm_error_kind_is_kept(self) -> None:
        self.assertEqual(classify_error(LLMError("reasoning_exhausted", "x")), "reasoning_exhausted")

    def test_timeout_and_auth(self) -> None:
        self.assertEqual(classify_error(TimeoutError("read timed out")), "timeout")
        self.assertEqual(classify_error(RuntimeError("LLM request failed with HTTP 403")), "auth_error")

    def test_parse_error(self) -> None:
        self.assertEqual(classify_error(ValueError("Failed to decode JSON")), "parse_error")


class OutcomeTests(unittest.TestCase):
    def test_no_items_and_no_error_is_empty(self) -> None:
        self.assertEqual(derive_outcome(0, [STAGE_EMPTY], "empty"), OUTCOME_EMPTY)

    def test_no_items_with_error_is_failed(self) -> None:
        self.assertEqual(derive_outcome(0, [STAGE_ERROR], "empty"), OUTCOME_FAILED)

    def test_degraded_when_a_source_fails(self) -> None:
        self.assertEqual(derive_outcome(5, [STAGE_DEGRADED], "ok"), OUTCOME_DEGRADED)

    def test_all_good(self) -> None:
        self.assertEqual(derive_outcome(5, ["ok"], "ok"), OUTCOME_OK)

    def test_digest_failure_dominates(self) -> None:
        self.assertEqual(derive_outcome(5, ["ok"], "failed"), OUTCOME_FAILED)


class ManifestTests(unittest.TestCase):
    def test_footer_only_written_when_not_ok(self) -> None:
        recorder = RunRecorder("evening", "2026-12-08")
        manifest = recorder.finalize(OUTCOME_OK, totals={"collected": 3})
        self.assertEqual(render_status_footer(manifest), "")

        manifest.outcome = OUTCOME_DEGRADED
        manifest.reasons.append("collect:feishu_group（auth_error）：HTTP 403")
        footer = render_status_footer(manifest, "runs/run-2026-12-08-evening.json")
        self.assertIn("运行状态：降级", footer)
        self.assertIn("HTTP 403", footer)

    def test_strip_footer_roundtrip(self) -> None:
        recorder = RunRecorder("evening", "2026-12-08")
        manifest = recorder.finalize(OUTCOME_EMPTY)
        body = "【今日必读】\n无\n\n【值得留意】\n无\n\n【可忽略】\n无"
        combined = body + "\n" + render_status_footer(manifest)
        self.assertEqual(strip_status_footer(combined), body)
        self.assertNotIn("run-status", strip_status_footer(combined))

    def test_save_and_read(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            recorder = RunRecorder("evening", "2026-12-08")
            recorder.add("collect:rss", status=STAGE_ERROR, detail="boom", error_kind="network_error")
            manifest = recorder.finalize(OUTCOME_FAILED, totals={"collected": 0}, usage={"calls": 1})
            path = recorder.save(temporary)

            self.assertTrue(path.exists())
            self.assertTrue((Path(temporary) / "latest.json").exists())
            loaded = read_manifest(path)
            assert loaded is not None
            self.assertEqual(loaded.outcome, OUTCOME_FAILED)
            self.assertEqual(loaded.stages[0].error_kind, "network_error")
            self.assertIn("运行", "\n".join(loaded.summary_lines()))
            self.assertIn("failed", json.dumps(loaded.to_dict()))


if __name__ == "__main__":
    unittest.main()
