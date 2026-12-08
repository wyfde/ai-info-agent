"""流水线层：把「采集 → 生成 → 落盘 → 投递」串起来，并给每一步留证据。

设计原则（这三条是从 79 天线上运行里换来的）：
1. 任何一段失败都不许静默：要么带上原因继续，要么带着原因失败。
2. 每次运行都产出一份 runs/*.json 体检报告，能回答「今天为什么是空的」。
3. 只发一条真相：日报文件里附带的脚注和体检报告来自同一份 manifest，不会互相矛盾。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .bitable import FeishuBitableSender, parse_digest
from .collectors import collect_with_status
from .config import load_config
from .diagnostics import (
    OUTCOME_EMPTY,
    OUTCOME_FAILED,
    STAGE_DEGRADED,
    STAGE_EMPTY,
    STAGE_ERROR,
    STAGE_OK,
    RunRecorder,
    derive_outcome,
    read_manifest,
    render_status_footer,
    strip_status_footer,
)
from .digest import DigestGenerator, count_digest_chars, validate_digest
from .feishu import FeishuSender
from .llm import OpenAICompatibleLLM
from .logging_setup import get_logger
from .models import SourceItem
from .usage import UsageTracker, default_log_path

logger = get_logger("pipeline")


def now_in_timezone(config: dict) -> datetime:
    timezone_name = str(config.get("timezone", "Asia/Shanghai"))
    try:
        return datetime.now(ZoneInfo(timezone_name))
    except ZoneInfoNotFoundError:
        return datetime.now().astimezone()


def raw_path(config: dict, coverage_date: date) -> Path:
    return Path(config["raw_dir"]) / f"sources-{coverage_date.isoformat()}.json"


def digest_path(config: dict, coverage_date: date) -> Path:
    return Path(config["output_dir"]) / f"AI日报-{coverage_date.isoformat()}.md"


def runs_dir(config: dict) -> Path:
    return Path(config.get("runs_dir") or Path(config["project_root"]) / "runs")


def _relative(path: Path, config: dict) -> str:
    """统一用正斜杠：脚注里的路径在 Windows 和 Ubuntu 上要长得一样。"""
    try:
        return path.resolve().relative_to(Path(config["project_root"]).resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def build_llm(config: dict, tracker: UsageTracker) -> OpenAICompatibleLLM:
    llm_config = config.get("llm") or {}
    return OpenAICompatibleLLM(llm_config, usage_tracker=tracker)


def new_tracker(config: dict) -> UsageTracker:
    llm_config = config.get("llm") or {}
    return UsageTracker(
        model=str(llm_config.get("model", "")),
        log_path=default_log_path(config),
        prices=llm_config.get("prices"),
    )


def save_items(config: dict, coverage_date: date, items: list[SourceItem]) -> Path:
    path = raw_path(config, coverage_date)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps([item.to_dict() for item in items], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def load_items(config: dict, coverage_date: date) -> list[SourceItem]:
    path = raw_path(config, coverage_date)
    if not path.exists():
        return []
    value = json.loads(path.read_text(encoding="utf-8"))
    return [SourceItem.from_dict(item) for item in value if isinstance(item, dict)]


def _attach_collect_stages(recorder: RunRecorder, stages) -> int:
    """把采集阶段状态并入报告，返回采集到的原始条数（去重前）。"""
    collected = 0
    for stage in stages:
        recorder.manifest.stages.append(stage)
        if stage.name.startswith("collect:"):
            collected += stage.items
        if stage.status in {STAGE_ERROR, STAGE_DEGRADED}:
            label = f"{stage.name}（{stage.error_kind or stage.status}）：{stage.detail[:160]}"
            if label not in recorder.manifest.reasons:
                recorder.manifest.reasons.append(label)
    return collected


def _totals(collected: int, items: list[SourceItem], digest_text: str) -> dict:
    return {
        "collected": collected,
        "deduplicated": len(items),
        "digest_chars": count_digest_chars(strip_status_footer(digest_text)),
    }


def _finalize_and_save(
    recorder: RunRecorder,
    config: dict,
    outcome: str,
    totals: dict,
    tracker: UsageTracker,
) -> Path:
    manifest = recorder.finalize(outcome, totals=totals, usage=tracker.summary())
    path = recorder.save(runs_dir(config))
    for line in manifest.summary_lines():
        logger.info(line)
    logger.info("体检报告：%s", _relative(path, config))
    return path


def run_evening(config_path: str) -> tuple[Path, Path]:
    """晚间：采集 → 生成 → 写日报（含状态脚注）→ 落体检报告。"""
    config = load_config(config_path)
    current = now_in_timezone(config)
    coverage = current.date()
    recorder = RunRecorder("evening", coverage.isoformat())
    tracker = new_tracker(config)

    items, stages = collect_with_status(config, current)
    collected = _attach_collect_stages(recorder, stages)
    sources_path = save_items(config, coverage, items)

    llm = build_llm(config, tracker)
    result = DigestGenerator(llm).generate_with_status(items, coverage)
    recorder.add(
        "generate",
        status={
            "ok": STAGE_OK,
            "empty": STAGE_EMPTY,
            "degraded": STAGE_DEGRADED,
            "failed": STAGE_ERROR,
        }.get(result.status, STAGE_ERROR),
        items=len(items),
        detail="；".join(result.errors)[:400],
        error_kind=",".join(result.error_kinds),
    )

    outcome = derive_outcome(
        collected,
        [stage.status for stage in recorder.manifest.stages if stage.name != "generate"],
        result.status,
    )

    planned = runs_dir(config) / f"run-{coverage.isoformat()}-evening.json"
    totals = _totals(collected, items, result.text)
    footer = render_status_footer(
        _preview_manifest(recorder, outcome, totals), _relative(planned, config)
    )
    output_path = digest_path(config, coverage)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(result.text.rstrip() + "\n" + footer, encoding="utf-8")

    _finalize_and_save(recorder, config, outcome, totals, tracker)
    logger.info("采集 %s 条 → 去重后 %s 条 → %s 字", collected, len(items),
                count_digest_chars(result.text))
    logger.info("用量：%s", tracker.render_summary())
    return sources_path, output_path


def _preview_manifest(recorder: RunRecorder, outcome: str, totals: dict):
    """脚注要在落盘前生成，这里先给 manifest 填上结论与总量（落盘时会被正式值覆盖）。"""
    recorder.manifest.outcome = outcome
    recorder.manifest.totals = totals
    return recorder.manifest


def collect_and_save(config_path: str, at: datetime | None = None) -> tuple[list[SourceItem], Path]:
    config = load_config(config_path)
    current = at or now_in_timezone(config)
    coverage = current.date()
    recorder = RunRecorder("collect", coverage.isoformat())
    items, stages = collect_with_status(config, current)
    collected = _attach_collect_stages(recorder, stages)
    sources_path = save_items(config, coverage, items)
    recorder.add("write:sources", items=len(items), detail=_relative(sources_path, config))
    outcome = derive_outcome(collected, [s.status for s in recorder.manifest.stages], "ok")
    _finalize_and_save(
        recorder, config, outcome, _totals(collected, items, ""), new_tracker(config)
    )
    return items, sources_path


def generate_from_saved(config_path: str, coverage_date: date | None = None) -> Path:
    config = load_config(config_path)
    target_date = coverage_date or now_in_timezone(config).date()
    recorder = RunRecorder("generate", target_date.isoformat())
    tracker = new_tracker(config)
    items = load_items(config, target_date)
    if not items:
        # 关键区分：没有原始文件 ≠ 有文件但内容为空
        recorder.add(
            "load:sources",
            status=STAGE_EMPTY,
            detail=f"未找到 {_relative(raw_path(config, target_date), config)}，先跑 collect",
            error_kind="no_input",
        )
    else:
        recorder.add("load:sources", items=len(items), detail=_relative(raw_path(config, target_date), config))

    result = DigestGenerator(build_llm(config, tracker)).generate_with_status(items, target_date)
    recorder.add(
        "generate",
        status={
            "ok": STAGE_OK,
            "empty": STAGE_EMPTY,
            "degraded": STAGE_DEGRADED,
            "failed": STAGE_ERROR,
        }.get(result.status, STAGE_ERROR),
        items=len(items),
        detail="；".join(result.errors)[:400],
        error_kind=",".join(result.error_kinds),
    )
    outcome = derive_outcome(
        len(items),
        [stage.status for stage in recorder.manifest.stages],
        result.status,
    )
    planned = runs_dir(config) / f"run-{target_date.isoformat()}-generate.json"
    totals = _totals(len(items), items, result.text)
    footer = render_status_footer(
        _preview_manifest(recorder, outcome, totals), _relative(planned, config)
    )
    path = digest_path(config, target_date)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.text.rstrip() + "\n" + footer, encoding="utf-8")
    _finalize_and_save(recorder, config, outcome, totals, tracker)
    return path


def latest_previous_digest(config: dict, today: date) -> Path:
    output_dir = Path(config["output_dir"])
    candidates: list[tuple[date, Path]] = []
    for path in output_dir.glob("AI日报-*.md"):
        value = path.stem.removeprefix("AI日报-")
        try:
            candidate_date = date.fromisoformat(value)
        except ValueError:
            continue
        if candidate_date < today:
            candidates.append((candidate_date, path))
    if not candidates:
        raise FileNotFoundError(f"No previous digest found in {output_dir}")
    return max(candidates, key=lambda pair: pair[0])[1]


def run_morning(config_path: str, coverage_date: date | None = None) -> Path:
    """早间：读取日报 → 投递到飞书（表格或群消息）。

    投递前会做一次「值不值得发」的判断：纯日报一个字都没有（空模板）时不再调接口，
    直接把状态写进体检报告，避免每天用空内容去撞接口。
    """
    config = load_config(config_path)
    current = now_in_timezone(config)
    target_date = coverage_date or current.date()
    path = (
        digest_path(config, target_date)
        if coverage_date
        else latest_previous_digest(config, target_date)
    )
    if not path.exists():
        raise FileNotFoundError(path)

    delivered_date = coverage_date or date.fromisoformat(path.stem.removeprefix("AI日报-"))
    recorder = RunRecorder("morning", delivered_date.isoformat())
    tracker = new_tracker(config)

    text = path.read_text(encoding="utf-8")
    pure = strip_status_footer(text).strip()
    problems = validate_digest(pure)
    recorder.add(
        "read:digest",
        status=STAGE_OK if not problems else STAGE_DEGRADED,
        detail="；".join(problems),
        error_kind="invalid_format" if problems else "",
    )

    # 判断标准是「能不能解析出可投递条目」，而不是跟空模板逐字比对：
    # 线上已经出现过「无 / 无 / 无」被当成正常日报送进接口、抛 ValueError 的情况。
    entries = parse_digest(pure)
    if not entries:
        recorder.add(
            "deliver",
            status=STAGE_EMPTY,
            detail=f"日报没有可投递条目（{len(pure)} 字），跳过投递",
            error_kind="empty_digest",
        )
        _finalize_and_save(
            recorder, config, OUTCOME_EMPTY, _totals(0, [], pure), tracker
        )
        return path

    feishu = config["feishu"]
    delivered_count = 0
    try:
        if str(feishu.get("delivery", "message")).lower() == "bitable":
            bitable_config = {**feishu, **(feishu.get("bitable") or {})}
            delivered_count = FeishuBitableSender(bitable_config).send_digest(pure, delivered_date)
        else:
            FeishuSender(feishu).send(pure)
            delivered_count = 1
    except Exception as exc:
        recorder.add("deliver", status=STAGE_ERROR, detail=str(exc), error_kind=type(exc).__name__)
        _finalize_and_save(
            recorder, config, OUTCOME_FAILED, _totals(0, [], pure), tracker
        )
        raise

    recorder.add(
        "deliver",
        status=STAGE_OK,
        items=delivered_count,
        detail="已写入飞书多维表格" if delivered_count else "无新增记录（幂等跳过）",
    )
    outcome = derive_outcome(
        delivered_count or 1,
        [stage.status for stage in recorder.manifest.stages],
        "ok",
    )
    _finalize_and_save(
        recorder, config, outcome, _totals(delivered_count, [], pure), tracker
    )
    return path


def previous_date(config_path: str) -> date:
    config = load_config(config_path)
    return (now_in_timezone(config) - timedelta(days=1)).date()


def latest_manifest(config_path: str):
    config = load_config(config_path)
    return read_manifest(runs_dir(config) / "latest.json")
