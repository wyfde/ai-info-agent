"""用量层：从 LLM 响应里抠 token 用量、落 JSONL 日志、按天汇总、估算费用。

数据来源是服务端返回的 ``usage`` 字段（真实计费数字），不是本地估算。
本项目用 urllib 直接解析 JSON，所以这里处理的是 dict，而不是 SDK 对象。

为什么要有这一层：
- 「这个项目一天跑多少钱」是面试和被运维追问时躲不开的问题；
- 空日报排查时要能区分「没采到内容」和「采到内容但模型把 token 烧在了思考上」；
- JSONL 一行一次调用，可以逐条和平台账单对账。
"""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import Any, Mapping

from .logging_setup import get_logger

logger = get_logger("usage")

DEFAULT_PRICES = {
    "input_per_1m": 0.0,
    "input_cached_per_1m": 0.0,
    "output_per_1m": 0.0,
}


def extract_usage(usage: Mapping[str, Any] | None) -> dict[str, int]:
    """把不同后端的 usage 字段统一成 prompt/completion/total/cached。

    OpenAI : prompt_tokens / completion_tokens / total_tokens
             prompt_tokens_details.cached_tokens
    DeepSeek: prompt_cache_hit_tokens / prompt_cache_miss_tokens
    """
    if not usage:
        return {"prompt": 0, "completion": 0, "total": 0, "cached": 0}

    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))

    cached = 0
    details = usage.get("prompt_tokens_details")
    if isinstance(details, Mapping):
        cached = int(details.get("cached_tokens") or 0)
    if not cached:
        cached = int(usage.get("prompt_cache_hit_tokens") or 0)

    return {"prompt": prompt, "completion": completion, "total": total, "cached": cached}


def estimate_cost(
    prompt: int,
    cached: int,
    completion: int,
    prices: Mapping[str, Any] | None = None,
) -> float | None:
    """估算费用（元）。没配置单价时返回 None，绝不假装知道价格。"""
    price = {**DEFAULT_PRICES, **dict(prices or {})}
    if not any(float(price.get(key) or 0) for key in DEFAULT_PRICES):
        return None

    uncached = max(prompt - cached, 0)
    return (
        uncached / 1_000_000 * float(price["input_per_1m"])
        + cached / 1_000_000 * float(price["input_cached_per_1m"])
        + completion / 1_000_000 * float(price["output_per_1m"])
    )


class UsageTracker:
    """一次运行的用量累加器：record() 记一次，summary() 出总账。"""

    def __init__(
        self,
        model: str = "",
        log_path: str | Path | None = None,
        prices: Mapping[str, Any] | None = None,
    ):
        self.requested_model = model
        self.log_path = Path(log_path) if log_path else None
        self.prices = {**DEFAULT_PRICES, **dict(prices or {})}
        self.calls = 0
        self.prompt = 0
        self.cached = 0
        self.completion = 0
        self.total = 0
        self._entries: list[dict[str, Any]] = []

    def record(self, response: Mapping[str, Any] | None) -> dict[str, Any]:
        """记录一次调用：累加 + 落盘 + 打日志，返回本条明细。"""
        usage = extract_usage((response or {}).get("usage"))
        self.calls += 1
        self.prompt += usage["prompt"]
        self.cached += usage["cached"]
        self.completion += usage["completion"]
        self.total += usage["total"]

        entry: dict[str, Any] = {
            "time": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "request_id": str((response or {}).get("id") or "unknown"),
            "call": self.calls,
            "model_requested": self.requested_model,
            # 平台按「实际服务的模型」统计，可能和请求名不同
            "model_served": str((response or {}).get("model") or self.requested_model),
            "prompt_tokens": usage["prompt"],
            "cached_tokens": usage["cached"],
            "completion_tokens": usage["completion"],
            "total_tokens": usage["total"],
        }
        self._append_log(entry)
        self._entries.append(entry)
        logger.info(
            "第 %s 次模型调用：输入 %s（缓存命中 %s）+ 输出 %s = %s tokens",
            entry["call"],
            f"{entry['prompt_tokens']:,}",
            f"{entry['cached_tokens']:,}",
            f"{entry['completion_tokens']:,}",
            f"{entry['total_tokens']:,}",
        )
        return entry

    def _append_log(self, entry: Mapping[str, Any]) -> None:
        if self.log_path is None:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(dict(entry), ensure_ascii=False) + "\n")
        except OSError as exc:  # 日志写不了不能拖垮主流程
            logger.warning("写入用量日志失败：%s", exc)

    @property
    def entries(self) -> list[dict[str, Any]]:
        return list(self._entries)

    def summary(self) -> dict[str, Any]:
        cost = estimate_cost(self.prompt, self.cached, self.completion, self.prices)
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt,
            "cached_tokens": self.cached,
            "completion_tokens": self.completion,
            "total_tokens": self.total,
            "cost": cost,
            "log_path": str(self.log_path) if self.log_path else "",
        }

    def render_summary(self) -> str:
        if self.calls == 0:
            return "本次没有调用模型。"
        data = self.summary()
        lines = [
            f"模型调用 {data['calls']} 次",
            f"输入 {data['prompt_tokens']:,} tokens（缓存命中 {data['cached_tokens']:,}）",
            f"输出 {data['completion_tokens']:,} tokens",
        ]
        if data["cost"] is None:
            lines.append("估算费用：未配置单价（在 config 的 llm.prices 里填单价后显示）")
        else:
            lines.append(f"估算费用：约 ¥{data['cost']:.4f}")
        return "；".join(lines)


USAGE_LOG_NAME = "usage.log"


def default_log_path(config: Mapping[str, Any]) -> Path:
    root = Path(str(config.get("project_root") or "."))
    configured = str((config.get("llm") or {}).get("usage_log") or "").strip()
    return Path(configured) if configured else root / USAGE_LOG_NAME


def load_usage_entries(path: str | Path) -> list[dict[str, Any]]:
    """读 JSONL 用量日志，坏行跳过而不是整体报错。"""
    log_path = Path(path)
    if not log_path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with log_path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries


def summarize_entries(
    entries: list[dict[str, Any]],
    prices: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """按天聚合：每天调用次数、token、估算费用。"""
    days: dict[str, dict[str, Any]] = {}
    for entry in entries:
        day = str(entry.get("time", ""))[:10] or "unknown"
        bucket = days.setdefault(
            day,
            {"date": day, "calls": 0, "prompt": 0, "cached": 0, "completion": 0, "total": 0},
        )
        bucket["calls"] += 1
        bucket["prompt"] += int(entry.get("prompt_tokens") or 0)
        bucket["cached"] += int(entry.get("cached_tokens") or 0)
        bucket["completion"] += int(entry.get("completion_tokens") or 0)
        bucket["total"] += int(entry.get("total_tokens") or 0)

    for bucket in days.values():
        bucket["cost"] = estimate_cost(
            bucket["prompt"], bucket["cached"], bucket["completion"], prices
        )
    return {"days": [days[key] for key in sorted(days)], "total": {"entries": len(entries)}}
