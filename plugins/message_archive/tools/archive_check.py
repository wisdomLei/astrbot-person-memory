#!/usr/bin/env python3
"""归档一致性校验 CLI（只读）。

检查 JSONL 行可解析、attachment 的 archive_path 是否存在/大小 sha 是否匹配、
孤儿媒体与缺失媒体，输出摘要；发现问题退出码为 1。

用法：
    python tools/archive_check.py [--root PATH] [--json]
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

from archive.check import check_consistency  # noqa: E402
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


def default_data_root() -> Path | None:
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
        return root
    return plugin_data


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="校验 message_archive 归档一致性")
    parser.add_argument("--root", default="", help="归档数据根目录（含 messages/ media/）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.root) if args.root else default_data_root()
    if root is None:
        print("无法推导归档目录，请用 --root 指定", file=sys.stderr)
        return 2
    report = check_consistency(root)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        messages = report["messages"]
        attachments = report["attachments"]
        media = report["media"]
        print(f"归档目录：{report['root']}")
        print(f"结果：{'通过' if report['ok'] else '发现问题'}")
        print(
            f"消息：{messages['scopes']} 个会话，{messages['files']} 个文件，"
            f"{messages['records']} 条记录，坏行 {messages['invalid_lines']}"
        )
        print(
            f"附件：共 {attachments['total']}，已入库 {attachments['archived']}，"
            f"未入库 {attachments['unarchived']}，旧格式 {attachments['legacy']}，"
            f"缺失 {attachments['missing']}，大小不符 {attachments['size_mismatch']}，"
            f"sha 不符 {attachments['sha_mismatch']}，越界 {attachments['outside_media']}"
        )
        print(
            f"媒体：{media['files']} 个文件共 {media['bytes']} 字节，"
            f"被引用 {media['referenced_files']}，孤儿 {media['orphan_files']} "
            f"（{media['orphan_bytes']} 字节），临时文件 {media['temp_files']}"
        )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
