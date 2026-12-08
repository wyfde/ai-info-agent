"""离线端到端测试：不联网、不花钱，验证「失败要留证据」这条约定。

用假模型 + 假采集器跑完整 run_evening / run_morning，检查三件过去没人管的事：
1. 采不到内容时，日报和体检报告要说清「没内容」，而不是假装正常；
2. 单个来源挂了，日报照出，但标记降级；
3. 模型死活调不通，日报仍然落盘，但结论是失败。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_job_intel import pipeline
from ai_job_intel.diagnostics import (
    OUTCOME_DEGRADED,
    OUTCOME_EMPTY,
    OUTCOME_FAILED,
    OUTCOME_OK,
    STATUS_MARKER,
    read_manifest,
)
from ai_job_intel.llm import LLMError


VALID_DIGEST = """【今日必读】
1.《OpenAI 发布新模型》 [原文](https://example.com/a)
新模型提升了工具调用能力。求职者应在作品集里展示真实业务流程。

【值得留意】
《AI 客服落地观察》 [原文](https://example.com/b)

【可忽略】
论文解读、纯技术原理共 2 篇。"""


class FakeLLM:
    """替代 OpenAICompatibleLLM：输出可控、可制造异常、会记账。"""

    output = VALID_DIGEST
    error: Exception | None = None

    def __init__(self, config, usage_tracker=None):
        self.usage_tracker = usage_tracker

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        if FakeLLM.error is not None:
            raise FakeLLM.error
        if self.usage_tracker is not None:
            self.usage_tracker.record(
                {
                    "id": "fake-request",
                    "model": "fake-model",
                    "usage": {"prompt_tokens": 300, "completion_tokens": 50, "total_tokens": 350},
                }
            )
        return FakeLLM.output


class BrokenRssCollector:
    """模拟某个来源整体崩掉（比如证书过期、域名挂了）。"""

    def __init__(self, feeds, timeout: int = 60):
        self.errors: list[dict[str, str]] = []

    def collect(self, since, now):
        raise RuntimeError("rss source exploded")


def make_project(root: Path) -> Path:
    config = {
        "timezone": "Asia/Shanghai",
        "window_hours": 24,
        "inbox_dir": "data/inbox",
        "raw_dir": "data/raw",
        "output_dir": "outputs",
        "runs_dir": "runs",
        "llm": {
            "base_url": "https://api.example.com",
            "model": "fake-model",
            "api_key": "test-key",
            "prices": {"input_per_1m": 0, "input_cached_per_1m": 0, "output_per_1m": 0},
        },
        "wechat": {"rss_feeds": []},
        "feishu": {"group_chats": [], "app_id_env": "TEST_APP_ID", "app_secret_env": "TEST_SECRET"},
    }
    config_path = root / "config" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    (root / "data" / "inbox").mkdir(parents=True, exist_ok=True)
    return config_path


class OfflinePipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeLLM.output = VALID_DIGEST
        FakeLLM.error = None
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.config_path = make_project(self.root)
        self.today = pipeline.now_in_timezone(pipeline.load_config(str(self.config_path))).date()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _patch_llm(self):
        return mock.patch.object(pipeline, "OpenAICompatibleLLM", FakeLLM)

    def _add_inbox_item(self) -> None:
        (self.root / "data" / "inbox" / "note.md").write_text("# 测试文章\n正文内容", encoding="utf-8")

    def _digest(self) -> str:
        path = self.root / "outputs" / f"AI日报-{self.today.isoformat()}.md"
        return path.read_text(encoding="utf-8")

    def _manifest(self):
        manifest = read_manifest(self.root / "runs" / "latest.json")
        self.assertIsNotNone(manifest)
        return manifest

    def test_empty_collection_is_reported_as_empty(self) -> None:
        with self._patch_llm():
            _sources, digest_path = pipeline.run_evening(str(self.config_path))

        text = self._digest()
        self.assertIn("【今日必读】", text)
        self.assertIn(STATUS_MARKER, text)
        self.assertIn("运行状态：无内容", text)
        self.assertTrue(digest_path.exists())

        manifest = self._manifest()
        self.assertEqual(manifest.outcome, OUTCOME_EMPTY)
        names = [stage.name for stage in manifest.stages]
        self.assertIn("collect:local_inbox", names)
        self.assertIn("dedupe", names)
        # 没采到内容就不该调模型，也就不该有 token 消耗
        self.assertEqual(manifest.usage.get("calls"), 0)

    def test_successful_run_has_no_status_footer(self) -> None:
        self._add_inbox_item()
        with self._patch_llm():
            pipeline.run_evening(str(self.config_path))

        text = self._digest()
        self.assertNotIn(STATUS_MARKER, text)
        self.assertIn("【今日必读】", text)

        manifest = self._manifest()
        self.assertEqual(manifest.outcome, OUTCOME_OK)
        self.assertGreaterEqual(manifest.usage.get("calls", 0), 1)
        self.assertGreater(manifest.totals.get("digest_chars", 0), 0)

    def test_one_broken_source_degrades_but_still_publishes(self) -> None:
        self._add_inbox_item()
        with self._patch_llm():
            with mock.patch("ai_job_intel.collectors.RssCollector", BrokenRssCollector):
                pipeline.run_evening(str(self.config_path))

        manifest = self._manifest()
        self.assertEqual(manifest.outcome, OUTCOME_DEGRADED)
        self.assertTrue(any("collect:rss" in reason for reason in manifest.reasons))
        self.assertIn("运行状态：降级", self._digest())

    def test_llm_failure_still_writes_digest_with_failure_reason(self) -> None:
        self._add_inbox_item()
        FakeLLM.error = LLMError("http_error", "HTTP 500 from provider")
        with self._patch_llm():
            pipeline.run_evening(str(self.config_path))

        text = self._digest()
        self.assertIn("运行状态：失败", text)
        self.assertIn("http_error", text)

        manifest = self._manifest()
        self.assertEqual(manifest.outcome, OUTCOME_FAILED)
        generate = next(stage for stage in manifest.stages if stage.name == "generate")
        self.assertEqual(generate.status, "error")
        self.assertIn("http_error", generate.error_kind)

    def test_invalid_shape_after_retries_is_degraded_not_blank(self) -> None:
        # 源里有带链接的条目 → 日报的每个条目都被要求附链接
        (self.root / "data" / "inbox" / "items.json").write_text(
            json.dumps(
                [{"title": "带链接的文章", "url": "https://example.com/x", "content": "正文"}],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # 三个标题都在，但必读条目缺链接 —— 属于「能用但要标记」的情况
        FakeLLM.output = (
            "【今日必读】\n1.《没有链接的条目》\n只有一句正文。\n\n"
            "【值得留意】\n无\n\n【可忽略】\n无"
        )
        with self._patch_llm():
            pipeline.run_evening(str(self.config_path))

        manifest = self._manifest()
        self.assertEqual(manifest.outcome, OUTCOME_DEGRADED)
        # 有正文就发正文，不能因为格式不完美就把整份丢掉
        self.assertIn("没有链接的条目", self._digest())
        self.assertIn("运行状态：降级", self._digest())

    def test_morning_skips_empty_digest_without_touching_feishu(self) -> None:
        with self._patch_llm():
            pipeline.run_evening(str(self.config_path))

        with mock.patch("ai_job_intel.bitable.FeishuBitableSender.send_digest") as sender:
            path = pipeline.run_morning(str(self.config_path), self.today)

        sender.assert_not_called()
        self.assertTrue(path.exists())
        manifest = self._manifest()
        self.assertEqual(manifest.mode, "morning")
        self.assertEqual(manifest.outcome, OUTCOME_EMPTY)
        deliver = next(stage for stage in manifest.stages if stage.name == "deliver")
        self.assertEqual(deliver.error_kind, "empty_digest")


if __name__ == "__main__":
    unittest.main()
