#!/usr/bin/env python3
"""归档保留策略清理 CLI（默认 dry-run，需 --apply 才删除）。

只清理归档自身数据目录下超过天数的消息 JSONL 与未被引用的过期媒体文件。

用法：
    python tools/archive_prune.py [--root PATH] [--days N] [--apply] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from archive.migration import resolve_plugin_config  # noqa: E402
from archive.retention import prune_archive  # noqa: E402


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


def default_data_root() -> tuple[Path | None, int]:
    try:
        from astrbot.api.star import StarTools

        plugin_data = Path(StarTools.get_data_dir("message_archive"))
    except Exception:  # noqa: BLE001
        data = _astrbot_data_dir()
        if data is None:
            return None, 0
        plugin_data = data / "plugin_data" / "message_archive"
    config = resolve_plugin_config(plugin_data, "message_archive")
    raw_dir = str(config.get("data_dir") or "").strip()
    if raw_dir:
        root = Path(raw_dir)
        if not root.is_absolute():
            root = plugin_data / root
    else:
        root = plugin_data
    try:
        days = int(config.get("retention_days") or 0)
    except (TypeError, ValueError):
        days = 0
    return root, max(0, days)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="按保留策略清理 message_archive 归档")
    parser.add_argument("--root", default="", help="归档数据根目录（含 messages/ media/）")
    parser.add_argument("--days", type=int, default=None, help="保留天数；0 = 永久保留")
    parser.add_argument("--apply", action="store_true", help="真正执行删除（默认 dry-run）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    default_root, config_days = default_data_root()
    root = Path(args.root) if args.root else default_root
    if root is None:
        print("无法推导归档目录，请用 --root 指定", file=sys.stderr)
        return 2
    days = config_days if args.days is None else max(0, int(args.days))
    report = prune_archive(
        root,
        retention_days=days,
        dry_run=not args.apply,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif not report["enabled"]:
        print("未启用保留策略（retention_days=0，默认永久保留），未做任何删除。")
    else:
        mode = "演练（未删除）" if report["dry_run"] else "已执行"
        print(f"归档清理{mode}：保留 {report['retention_days']} 天，截止日期 {report['cutoff']}")
        print(
            "消息：扫描 {scanned} 个文件，{verb} {deleted} 个（{size} 字节）".format(
                scanned=report["messages"]["scanned_files"],
                verb="预计删除" if report["dry_run"] else "已删除",
                deleted=report["messages"]["deleted_files"],
                size=report["messages"]["deleted_bytes"],
            )
        )
        print(
            "媒体：扫描 {scanned} 个文件，被引用 {ref}，孤儿 {orphan}，{verb} {deleted} 个（{size} 字节）".format(
                scanned=report["media"]["scanned_files"],
                ref=report["media"]["referenced_files"],
                orphan=report["media"]["orphan_files"],
                verb="预计删除" if report["dry_run"] else "已删除",
                deleted=report["media"]["deleted_files"],
                size=report["media"]["deleted_bytes"],
            )
        )
        if report["dry_run"]:
            print("确认无误后加 --apply 执行删除。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
