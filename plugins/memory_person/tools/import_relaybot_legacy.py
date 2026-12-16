"""把 RelayBot 旧记忆快照导入 memory_person（源目录只读、可重复执行）。

旧布局（RelayBot）::

    <from>/<hex(旧会话 ID)>/
        entities/*.md
        points/<YYYYMMDD>/*.md
        revisions/<id>.<时间戳>.md
        extract/<YYYY-MM-DD>      # 忽略
        log.jsonl                 # 忽略
        .index.json               # 派生索引，只做可读性检查

会话映射（规则见 ``tools/legacy_import.py``）::

    wechat:default/<room>@chatroom -> wechat_golem_default:GroupMessage:<room>@chatroom
    wechat:default/wxid_xxx        -> wechat_golem_default:FriendMessage:wxid_xxx

无法识别的桶目录只列进报告，**不会**回落到 ``legacy:<旧ID>`` 去猜。

用法（在仓库根目录）::

    python plugins/memory_person/tools/import_relaybot_legacy.py \
        --from "C:/path/to/RelayBot/data/plugins/memory/memory" \
        --target "<plugin_data>/memory_person" --dry-run

    # 真正写库时去掉 --dry-run；重复执行不会产生重复文档（同 id 原子覆盖）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from tools.legacy_import import ScopePlan  # noqa: E402
from memory.importer import (  # noqa: E402
    ImportError_,
    ImportOptions,
    resolve_store_root,
    run_import,
)
from memory.store import MemoryStore, decode_scope  # noqa: E402

IGNORED_DIRS = {"backups"}


@dataclass
class BucketScan:
    plan: ScopePlan = field(default_factory=ScopePlan)
    undecodable: list[str] = field(default_factory=list)
    ignored_top_dirs: list[str] = field(default_factory=list)
    buckets: int = 0


def scan_buckets(source: Path) -> BucketScan:
    """只扫描一层桶目录；不读 .md 内容，46004 个文件也不会进内存。"""
    result = BucketScan()
    for child in sorted(source.iterdir(), key=lambda path: path.name):
        if not child.is_dir():
            continue
        if child.name.lower() in IGNORED_DIRS:
            result.ignored_top_dirs.append(child.name)
            continue
        result.buckets += 1
        old_id = decode_scope(child.name)
        if old_id is None:
            result.undecodable.append(child.name)
            continue
        result.plan.add(old_id)
    return result


def _store_stats(root: Path) -> dict[str, int]:
    if not root.is_dir():
        return {"scopes": 0, "entries": 0, "revisions": 0}
    try:
        stats = MemoryStore(root).stats()
    except OSError:
        return {"scopes": 0, "entries": 0, "revisions": 0}
    return {
        "scopes": stats.scopes,
        "entries": stats.entries,
        "revisions": stats.revisions,
    }


def run(
    source: Path,
    target: Path,
    *,
    dry_run: bool = False,
    unmapped_policy: str = "skip",
) -> dict:
    """执行一次导入并返回可序列化的报告。"""
    started = time.perf_counter()
    scan = scan_buckets(source)
    duplicates = scan.plan.duplicate_targets()
    if duplicates:
        detail = "; ".join(
            f"{new_id} <- {', '.join(old_ids)}" for new_id, old_ids in duplicates
        )
        raise ImportError_(f"多个旧会话映射到同一个新 scope：{detail}")

    options = ImportOptions(
        from_dir=str(source),
        to_dir=str(target),
        scope_map=scan.plan.scope_map(),
        unmapped_policy=unmapped_policy,
        dry_run=dry_run,
    )
    store_root = resolve_store_root(options.to_dir)
    before = _store_stats(store_root)
    report = run_import(options)
    after = before if dry_run else _store_stats(store_root)

    return {
        "plugin": "memory_person",
        "source": str(source),
        "target": str(target),
        "store_root": str(store_root),
        "dry_run": dry_run,
        "buckets": scan.buckets,
        "mapping": dict(sorted(scan.plan.mapping.items())),
        "already_new": list(scan.plan.already_new),
        "unknown_scopes": list(scan.plan.unknown),
        "undecodable_bucket_names": list(scan.undecodable),
        "ignored_top_dirs": list(scan.ignored_top_dirs),
        # run_import 会把 backups/ 和无法解码的顶层目录也记进 skipped；
        # 这里把「目录级跳过」和「条目级跳过」拆开，便于核对。
        "skipped_entries": max(
            0,
            report.skipped
            - len(scan.ignored_top_dirs)
            - len(scan.undecodable)
            - report.unmapped_conversations,
        ),
        "duplicate_targets": [
            {"new": new_id, "old": old_ids} for new_id, old_ids in duplicates
        ],
        "import": {
            "conversations": report.conversations,
            "entries": report.entries,
            "revisions": report.revisions,
            "unmapped_conversations": report.unmapped_conversations,
            "unmapped_entries": report.unmapped_entries,
            "skipped": report.skipped,
            "ignored": report.ignored,
        },
        "before": before,
        "after": after,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
    }


def _print_report(result: dict) -> None:
    print(f"[memory_person] RelayBot 旧记忆导入（{'dry-run' if result['dry_run'] else 'write'}）")
    print(f"  源目录: {result['source']}")
    print(f"  目标:   {result['target']}（store: {result['store_root']}）")
    print(f"  桶目录: {result['buckets']}")

    print(f"  映射 ({len(result['mapping'])}):")
    if not result["mapping"]:
        print("    -")
    for old_id, new_id in result["mapping"].items():
        print(f"    {old_id} -> {new_id}")

    print(f"  无法识别的旧会话 ({len(result['unknown_scopes'])}):")
    for old_id in result["unknown_scopes"]:
        print(f"    {old_id}")
    if not result["unknown_scopes"]:
        print("    -")
    if result["undecodable_bucket_names"]:
        print(f"  无法解码的桶目录名 ({len(result['undecodable_bucket_names'])}):")
        for name in result["undecodable_bucket_names"]:
            print(f"    {name}")
    if result["ignored_top_dirs"]:
        print(
            "  忽略的顶层目录: "
            + ", ".join(result["ignored_top_dirs"])
            + "（旧导入器会把它们计入 skipped，但不是条目）"
        )

    imported = result["import"]
    print(
        "  导入结果: "
        f"conversations={imported['conversations']} entries={imported['entries']} "
        f"revisions={imported['revisions']} skipped={imported['skipped']} "
        f"(其中条目级跳过={result['skipped_entries']}) "
        f"ignored={imported['ignored']} "
        f"unmapped_conversations={imported['unmapped_conversations']} "
        f"unmapped_entries={imported['unmapped_entries']}"
    )
    before, after = result["before"], result["after"]
    print(
        "  库内条数: "
        f"entries {before['entries']} -> {after['entries']}，"
        f"revisions {before['revisions']} -> {after['revisions']}，"
        f"scopes {before['scopes']} -> {after['scopes']}"
    )
    print(f"  耗时: {result['elapsed_seconds']}s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导入 RelayBot 旧记忆快照（源目录只读）")
    parser.add_argument(
        "--from",
        dest="from_dir",
        required=True,
        help="RelayBot memory/memory 根目录（含 hex 桶目录）",
    )
    parser.add_argument(
        "--target",
        required=True,
        help="插件数据目录（如 AstrBot/data/plugin_data/memory_person）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写任何文件")
    parser.add_argument(
        "--unmapped-policy",
        choices=("legacy", "keep", "skip"),
        default="skip",
        help="未识别旧会话的处理方式，默认 skip（不猜测）",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = parser.parse_args(argv)

    source = Path(args.from_dir)
    target = Path(args.target)
    if not source.is_dir():
        print(f"import failed: --from 不是目录：{source}", file=sys.stderr)
        return 2
    try:
        result = run(
            source,
            target,
            dry_run=args.dry_run,
            unmapped_policy=args.unmapped_policy,
        )
    except (ImportError_, OSError, ValueError) as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_report(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
