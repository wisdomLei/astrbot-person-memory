#!/usr/bin/env python3
"""把旧 memory_person 消息副本迁移到 message_archive 归档目录（CLI）。

默认目标：``data/plugin_data/message_archive/messages``（或插件配置 data_dir）；
默认来源：memory_person 的插件数据目录（优先读其配置 messages_dir/data_dir，
再回退 memory/messages 与 messages）。迁移幂等：不删源文件、不覆盖目标，
坏文件跳过并告警。

用法：
    python tools/migrate_from_memory_person.py --target PATH [--source PATH ...]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from archive.migration import (  # noqa: E402
    migrate_from_memory_person,
    resolve_plugin_config,
)


def _astrbot_data_dir() -> Path | None:
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path())
    except Exception:  # noqa: BLE001
        pass
    root = os.environ.get("ASTRBOT_ROOT")
    if root:
        return Path(root) / "data"
    return None


def _default_target() -> Path | None:
    try:
        from astrbot.api.star import StarTools

        plugin_data = Path(StarTools.get_data_dir("message_archive"))
    except Exception:  # noqa: BLE001
        data = _astrbot_data_dir()
        if data is None:
            return None
        plugin_data = data / "plugin_data" / "message_archive"
    config = resolve_plugin_config(plugin_data, "message_archive")
    raw_dir = str(config.get("data_dir") or "").strip()
    if raw_dir:
        root = Path(raw_dir)
        if not root.is_absolute():
            root = plugin_data / root
    else:
        root = plugin_data
    return root / "messages"


def _default_memory_plugin_data() -> Path | None:
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir("memory_person"))
    except Exception:  # noqa: BLE001
        data = _astrbot_data_dir()
        if data is None:
            return None
        return data / "plugin_data" / "memory_person"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="迁移旧 memory_person 消息 JSONL 到 message_archive"
    )
    parser.add_argument(
        "--target",
        default="",
        help="归档 messages 目录（默认按 message_archive 插件数据目录推导）",
    )
    parser.add_argument(
        "--source",
        action="append",
        default=[],
        help="旧消息目录，可重复；省略时按 memory_person 插件数据目录推导",
    )
    parser.add_argument(
        "--memory-plugin-data",
        default="",
        help="memory_person 插件数据目录（读取其配置与默认目录）",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    target = Path(args.target) if args.target else _default_target()
    if target is None:
        print("无法推导归档目录，请用 --target 指定", file=sys.stderr)
        return 2
    source_roots = [Path(item) for item in args.source] if args.source else None
    memory_data = (
        Path(args.memory_plugin_data)
        if args.memory_plugin_data
        else (_default_memory_plugin_data() if source_roots is None else None)
    )
    report = migrate_from_memory_person(
        target,
        memory_plugin_data=memory_data,
        source_roots=source_roots,
    )
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(
            "迁移完成：复制 {copied}，跳过已存在 {existing}，坏文件 {bad}，失败 {failed}".format(
                copied=report.copied,
                existing=report.skipped_existing,
                bad=report.skipped_bad,
                failed=report.failed,
            )
        )
        print(f"目标目录：{report.target}")
        for source in report.sources:
            print(f"来源目录：{source}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
