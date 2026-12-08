"""诊断层：给每一次运行留一份「体检报告」。

解决的问题（真实踩过的坑）：
线上连续 79 天出报，其中 15 天内容是「无 / 无 / 无」。打开文件看不出任何原因——
是群里没人发消息？是飞书接口 403？还是模型把 token 烧在思考上了？
三种情况的处理方式完全不同，但产物长得一模一样。

所以这里做两件事：
1. 把一次运行拆成阶段（collect:xxx / generate / write / deliver），每段记状态、耗时、条数、错误类型；
2. 把结论落成 JSON（机器读，可做统计）＋ 一段人能读的脚注（附在日报末尾）。

错误分类型而不是一句 str(exc)：
- http_error      接口返回非 200（权限、限流、参数）
- auth_error      鉴权失败（token、密钥）
- parse_error     返回体解析不了（接口契约变了）
- timeout         超时
- network_error   连不上
- empty_content   调用成功但模型没吐正文（多为推理 token 吃满）
- reasoning_exhausted  推理模型把 max_tokens 全用在思维链上
- invalid_format  输出不符合格式约束（重试后仍不合格）
- unknown
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .logging_setup import get_logger

logger = get_logger("diagnostics")

STATUS_MARKER = "<!-- ai-job-intel:run-status -->"

STAGE_OK = "ok"
STAGE_EMPTY = "empty"
STAGE_DEGRADED = "degraded"
STAGE_ERROR = "error"
STAGE_SKIPPED = "skipped"

OUTCOME_OK = "ok"
OUTCOME_DEGRADED = "degraded"
OUTCOME_EMPTY = "empty"
OUTCOME_FAILED = "failed"

_OUTCOME_LABEL = {
    OUTCOME_OK: "正常",
    OUTCOME_DEGRADED: "降级",
    OUTCOME_EMPTY: "无内容",
    OUTCOME_FAILED: "失败",
}


def classify_error(exc: BaseException) -> str:
    """把异常归到一个可统计的类型，而不是只留一句人话。"""
    kind = getattr(exc, "kind", "")
    if isinstance(kind, str) and kind:
        return kind

    text = f"{type(exc).__name__}: {exc}"
    lowered = text.lower()
    if isinstance(exc, TimeoutError) or "timed out" in lowered or "timeout" in lowered:
        return "timeout"
    if "http 401" in lowered or "http 403" in lowered or "tenant token" in lowered or "permission" in lowered:
        return "auth_error"
    if "http " in lowered:
        return "http_error"
    if "json" in lowered or "decode" in lowered or "parse" in lowered:
        return "parse_error"
    if "connection" in lowered or "unreachable" in lowered or "urlopen" in lowered:
        return "network_error"
    return "unknown"


@dataclass(slots=True)
class StageStatus:
    """一个阶段的体检结果。"""

    name: str
    status: str = STAGE_OK
    items: int = 0
    duration_ms: int = 0
    detail: str = ""
    error_kind: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "items": self.items,
            "duration_ms": self.duration_ms,
            "detail": self.detail,
            "error_kind": self.error_kind,
        }

    def to_line(self) -> str:
        label = {
            STAGE_OK: "ok",
            STAGE_EMPTY: "empty",
            STAGE_DEGRADED: "degraded",
            STAGE_ERROR: "error",
            STAGE_SKIPPED: "skipped",
        }.get(self.status, self.status)
        parts = [f"{self.name}: {label}"]
        if self.items:
            parts.append(f"{self.items} 条")
        parts.append(f"{self.duration_ms}ms")
        if self.error_kind:
            parts.append(f"[{self.error_kind}]")
        if self.detail:
            parts.append(self.detail.replace("\n", " ")[:160])
        return "，".join(parts)


@dataclass(slots=True)
class RunManifest:
    """一次完整运行的报告：谁跑的、跑了多久、每段什么状态、最终什么结论。"""

    date: str
    mode: str
    started_at: str = ""
    finished_at: str = ""
    outcome: str = OUTCOME_OK
    stages: list[StageStatus] = field(default_factory=list)
    totals: dict[str, Any] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "mode": self.mode,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "outcome": self.outcome,
            "outcome_label": _OUTCOME_LABEL.get(self.outcome, self.outcome),
            "stages": [stage.to_dict() for stage in self.stages],
            "totals": self.totals,
            "reasons": self.reasons,
            "usage": self.usage,
        }

    def summary_lines(self) -> list[str]:
        lines = [
            f"运行 {self.date} / {self.mode}：{_OUTCOME_LABEL.get(self.outcome, self.outcome)}",
        ]
        lines.extend(f"  - {stage.to_line()}" for stage in self.stages)
        if self.reasons:
            lines.append("  原因：" + "；".join(self.reasons))
        if self.usage.get("calls"):
            lines.append(
                f"  模型：{self.usage['calls']} 次调用，"
                f"{self.usage.get('total_tokens', 0):,} tokens"
            )
        return lines


class RunRecorder:
    """包住一次运行，按阶段收集体检结果，最后落盘。"""

    def __init__(self, mode: str, coverage_date: str):
        self.manifest = RunManifest(date=coverage_date, mode=mode)
        self.manifest.started_at = datetime.now().astimezone().isoformat(timespec="seconds")

    def add(
        self,
        name: str,
        status: str = STAGE_OK,
        items: int = 0,
        duration_ms: int = 0,
        detail: str = "",
        error_kind: str = "",
    ) -> StageStatus:
        stage = StageStatus(
            name=name,
            status=status,
            items=items,
            duration_ms=duration_ms,
            detail=detail,
            error_kind=error_kind,
        )
        self.manifest.stages.append(stage)
        if status in {STAGE_ERROR, STAGE_DEGRADED}:
            label = f"{name}（{error_kind or status}）：{detail[:160]}"
            if label not in self.manifest.reasons:
                self.manifest.reasons.append(label)
        return stage

    @contextmanager
    def track(self, name: str) -> Iterator[StageStatus]:
        """计时 + 捕获异常。**会向外抛异常**，用于「这段失败就没法继续」的阶段。"""
        started = time.perf_counter()
        stage = StageStatus(name=name)
        try:
            yield stage
        except Exception as exc:
            stage.status = STAGE_ERROR
            stage.error_kind = classify_error(exc)
            stage.detail = str(exc)
            logger.error("%s 失败（%s）：%s", name, stage.error_kind, exc)
            raise
        finally:
            stage.duration_ms = int((time.perf_counter() - started) * 1000)
            self.manifest.stages.append(stage)
            if stage.status == STAGE_ERROR:
                self.manifest.reasons.append(
                    f"{name}（{stage.error_kind}）：{stage.detail[:160]}"
                )

    def finalize(self, outcome: str, totals: dict[str, Any] | None = None,
                 usage: dict[str, Any] | None = None) -> RunManifest:
        self.manifest.outcome = outcome
        self.manifest.totals = dict(totals or {})
        self.manifest.usage = dict(usage or {})
        self.manifest.finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
        return self.manifest

    def save(self, runs_dir: str | Path) -> Path:
        directory = Path(runs_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"run-{self.manifest.date}-{self.manifest.mode}.json"
        payload = json.dumps(self.manifest.to_dict(), ensure_ascii=False, indent=2)
        path.write_text(payload + "\n", encoding="utf-8")
        (directory / "latest.json").write_text(payload + "\n", encoding="utf-8")
        return path


def render_status_footer(manifest: RunManifest, manifest_path: str = "") -> str:
    """日报末尾的脚注。只在非正常时出现，正常时返回空串。"""
    if manifest.outcome == OUTCOME_OK:
        return ""

    lines = [
        "",
        STATUS_MARKER,
        "---",
        f"> ⚠️ 运行状态：{_OUTCOME_LABEL.get(manifest.outcome, manifest.outcome)}",
    ]
    if manifest.reasons:
        lines.append(f"> 原因：{'；'.join(manifest.reasons)[:600]}")
    totals = manifest.totals
    if totals:
        lines.append(
            f"> 采集 {totals.get('collected', 0)} 条 → 去重后 {totals.get('deduplicated', 0)} 条"
            f"；日报 {totals.get('digest_chars', 0)} 字"
        )
    if manifest_path:
        lines.append(f"> 详细记录：{manifest_path}")
    return "\n".join(lines) + "\n"


def strip_status_footer(text: str) -> str:
    """把脚注摘掉，得到「纯日报」——写表、解析、字数校验都只认纯日报。"""
    index = text.find(STATUS_MARKER)
    return text[:index].rstrip() if index >= 0 else text


def read_manifest(path: str | Path) -> RunManifest | None:
    manifest_path = Path(path)
    if not manifest_path.exists():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    stages = [
        StageStatus(
            name=str(item.get("name", "")),
            status=str(item.get("status", STAGE_OK)),
            items=int(item.get("items") or 0),
            duration_ms=int(item.get("duration_ms") or 0),
            detail=str(item.get("detail", "")),
            error_kind=str(item.get("error_kind", "")),
        )
        for item in data.get("stages") or []
        if isinstance(item, dict)
    ]
    return RunManifest(
        date=str(data.get("date", "")),
        mode=str(data.get("mode", "")),
        started_at=str(data.get("started_at", "")),
        finished_at=str(data.get("finished_at", "")),
        outcome=str(data.get("outcome", OUTCOME_OK)),
        stages=stages,
        totals=dict(data.get("totals") or {}),
        reasons=[str(item) for item in data.get("reasons") or []],
        usage=dict(data.get("usage") or {}),
    )


def derive_outcome(
    collected: int,
    stage_statuses: list[str],
    digest_status: str,
) -> str:
    """把各段状态归纳成一个结论。规则写在这里，别散在调用处。"""
    has_error = STAGE_ERROR in stage_statuses
    if digest_status == "failed":
        return OUTCOME_FAILED
    if collected == 0:
        return OUTCOME_FAILED if has_error else OUTCOME_EMPTY
    if digest_status == "degraded" or has_error or STAGE_DEGRADED in stage_statuses:
        return OUTCOME_DEGRADED
    return OUTCOME_OK
