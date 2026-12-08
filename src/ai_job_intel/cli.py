from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from .bitable import FeishuBitableSender
from .config import load_config
from .feishu import list_chats
from .llm import OpenAICompatibleLLM
from .logging_setup import configure as configure_logging
from .pipeline import (
    collect_and_save,
    generate_from_saved,
    latest_manifest,
    run_evening,
    run_morning,
)
from .usage import (
    default_log_path,
    load_usage_entries,
    summarize_entries,
)


DEFAULT_CONFIG = "config/config.json"


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-job-intel")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--quiet", action="store_true", help="只打印结果，不打印过程日志。")
    parser.add_argument("--log-file", default="", help="额外把过程日志写到文件（排查线上问题用）。")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("collect", help="Collect source items and save the raw JSON.")

    generate_parser = subparsers.add_parser("generate", help="Generate a digest from saved sources.")
    generate_parser.add_argument("--date", type=_date)

    send_parser = subparsers.add_parser("send", help="Send a digest to Feishu.")
    send_parser.add_argument("--date", type=_date)

    subparsers.add_parser("run-evening", help="Collect sources and generate today's digest.")
    subparsers.add_parser("run-morning", help="Send the latest previous digest to Feishu.")
    subparsers.add_parser("list-feishu-chats", help="List Feishu groups containing the bot.")
    subparsers.add_parser("check-llm", help="Test the configured LLM API connection.")
    subparsers.add_parser("check-bitable", help="List fields in the configured Bitable.")
    subparsers.add_parser("status", help="Print the latest run manifest (runs/latest.json).")
    subparsers.add_parser("usage", help="Summarize token usage from usage.log by day.")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)
    config_path = str(Path(args.config).expanduser().resolve())

    configure_logging(verbose=not args.quiet, log_file=args.log_file or None)

    if args.command == "collect":
        items, path = collect_and_save(config_path)
        print(f"Collected {len(items)} items: {path}")
        return 0
    if args.command == "generate":
        path = generate_from_saved(config_path, args.date)
        print(path)
        return 0
    if args.command == "send":
        path = run_morning(config_path, args.date)
        print(f"Sent: {path}")
        return 0
    if args.command == "run-evening":
        sources_path, output_path = run_evening(config_path)
        print(f"Sources: {sources_path}")
        print(f"Digest: {output_path}")
        return 0
    if args.command == "run-morning":
        path = run_morning(config_path)
        print(f"Sent: {path}")
        return 0
    if args.command == "list-feishu-chats":
        config = load_config(config_path)
        chats = list_chats(config["feishu"])
        print(json.dumps(chats, ensure_ascii=False, indent=2))
        return 0
    if args.command == "check-llm":
        config = load_config(config_path)
        llm = OpenAICompatibleLLM(config["llm"])
        response = llm.complete(
            "这是一次连接测试。",
            "只回复四个字：连接成功",
        )
        print(response)
        return 0
    if args.command == "check-bitable":
        config = load_config(config_path)
        feishu = config["feishu"]
        bitable_config = {**feishu, **(feishu.get("bitable") or {})}
        fields = FeishuBitableSender(bitable_config).list_fields()
        print(
            json.dumps(
                [
                    {
                        "field_id": field.get("field_id"),
                        "field_name": field.get("field_name"),
                        "type": field.get("type"),
                    }
                    for field in fields
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.command == "status":
        manifest = latest_manifest(config_path)
        if manifest is None:
            print("还没有运行记录（runs/latest.json 不存在）。先跑一次 run-evening。")
            return 0
        print("\n".join(manifest.summary_lines()))
        return 0
    if args.command == "usage":
        config = load_config(config_path)
        entries = load_usage_entries(default_log_path(config))
        report = summarize_entries(entries, (config.get("llm") or {}).get("prices"))
        if not report["days"]:
            print("暂无用量记录。")
            return 0
        for day in report["days"]:
            cost = day["cost"]
            cost_text = "单价未配置" if cost is None else f"≈¥{cost:.4f}"
            print(
                f"{day['date']}  调用 {day['calls']:>3} 次  "
                f"输入 {day['prompt']:>8,}  输出 {day['completion']:>7,}  "
                f"合计 {day['total']:>8,} tokens  {cost_text}"
            )
        return 0
    raise AssertionError(args.command)
