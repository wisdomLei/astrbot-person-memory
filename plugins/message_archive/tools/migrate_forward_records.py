#!/usr/bin/env python3
"""把旧 wechat_golem 转发索引迁移到 message_archive 归档目录（CLI）。

默认目标：``<message_archive data_dir>/forward_records``；
默认来源：``<wechat_golem 插件数据目录>/forward_records``。
迁移幂等：不删源文件、不覆盖目标，坏文件跳过并告警。

用法：
    python tools/migrate_forward_records.py --target PATH [--source PATH ...]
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

from archive.forward_records import migrate_forward_records  # noqa: E402
from archive.migration import resolve_plugin_config  # noqa: E402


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


def _plugin_data(name: str) -> Path | None:
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir(name))
    except Exception:  # noqa: BLE001
        data = _astrbot_data_dir()
        return data / "plugin_data" / name if data is not None else None


def _default_target() -> Path | None:
    plugin_data = _plugin_data("message_archive")
    if plugin_data is None:
        return None
    config = resolve_plugin_config(plugin_data, "message_archive")
    raw_dir = str(config.get("data_dir") or "").strip()
    if raw_dir:
        root = Path(raw_dir)
        if not root.is_absolute():
            root = plugin_data / root
    else:
        root = plugin_data
    return root / "forward_records"


def _default_wechat_plugin_data() -> Path | None:
    return _plugin_data("wechat_golem")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="迁移旧 wechat_golem 转发索引到 message_archive"
    )
    parser.add_argument(
        "--target",
        default="",
        help="归档 forward_records 目录（默认按 message_archive 插件数据目录推导）",
    )
    parser.add_argument(
        "--source",
        action="append",
        default=[],
        help="旧转发索引目录，可重复；省略时按 wechat_golem 插件数据目录推导",
    )
    parser.add_argument(
        "--wechat-plugin-data",
        default="",
        help="wechat_golem 插件数据目录（读取其 forward_records）",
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
    wechat_data = (
        Path(args.wechat_plugin_data)
        if args.wechat_plugin_data
        else (_default_wechat_plugin_data() if source_roots is None else None)
    )
    report = migrate_forward_records(
        target,
        wechat_plugin_data=wechat_data,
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
