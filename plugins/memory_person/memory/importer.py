"""从旧记忆快照一次性导入。

旧布局（只读）::

    <from>/<hex(旧会话 ID)>/
        entities/*.md
        points/<YYYYMMDD>/*.md
        revisions/<id>.<时间戳>.md
        extract/<YYYY-MM-DD>
        log.jsonl
        .index.json

``.index.json`` 是派生索引，本导入器只尝试解析（畸形也不影响导入），内容
一律忽略；``extract/`` 与 ``log.jsonl`` 也忽略。导入是幂等的：同样的输入
覆盖同样的 markdown 文件，不会产生重复文档。

CLI（在插件根目录执行）::

    python -m memory.importer --from <snapshot>/memory --to <插件数据目录> \
        --conversation-map conversation-map.json

``--to`` 是插件数据目录；store 写到其下的 ``memory/``。如果 ``--to`` 本身
就叫 ``memory`` 或已有 ``memory/`` 子目录，则不会再套一层。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .frontmatter import FrontmatterError, decode_entry
from .model import KINDS, UTC, Entry
from .scope import (
    ScopeMapError,
    load_scope_map_file,
    merge_scope_maps,
    parse_scope_map,
    resolve_scope,
)
from .store import MemoryStore, decode_scope

REVISION_FORMAT = "%Y%m%dT%H%M%S"


class ImportError_(RuntimeError):
    """导入失败。"""


@dataclass
class ImportReport:
    conversations: int = 0
    entries: int = 0
    revisions: int = 0
    unmapped_conversations: int = 0
    unmapped_entries: int = 0
    skipped: int = 0
    ignored: int = 0

    def __str__(self) -> str:
        return (
            f"conversations={self.conversations} entries={self.entries} "
            f"revisions={self.revisions} "
            f"unmapped_conversations={self.unmapped_conversations} "
            f"unmapped_entries={self.unmapped_entries} "
            f"skipped={self.skipped} ignored={self.ignored}"
        )


@dataclass
class ImportOptions:
    from_dir: str
    to_dir: str
    scope_map: dict[str, str] | None = None
    scope_map_file: str = ""
    unmapped_policy: str = "legacy"
    dry_run: bool = False


def resolve_store_root(to_dir: str | Path) -> Path:
    """把 ``--to`` 解析成真正的 store 根目录（与 Go 导入器一致）。"""
    clean = Path(str(to_dir).strip())
    if clean.name.lower() == "memory":
        return clean
    memory = clean / "memory"
    if memory.is_dir():
        return memory
    return memory


def _ensure_outside_source(source: Path, target: Path) -> None:
    source_abs = source.resolve()
    target_abs = target.resolve()
    if target_abs == source_abs or source_abs in target_abs.parents:
        raise ImportError_("--to 不能位于 --from 之内；旧快照必须只读")


def _load_mapping(options: ImportOptions) -> dict[str, str]:
    from_file = load_scope_map_file(options.scope_map_file)
    inline = parse_scope_map(options.scope_map or {})
    return merge_scope_maps(from_file, inline)


def _parse_revision_time(stamp: str) -> datetime:
    head, _, fraction = stamp.partition(".")
    try:
        parsed = datetime.strptime(head, REVISION_FORMAT).replace(tzinfo=UTC)
    except ValueError as exc:
        raise ValueError("revision 时间戳不合法") from exc
    if fraction:
        if not fraction.isdigit():
            raise ValueError("revision 时间戳不合法")
        parsed = parsed.replace(microsecond=int((fraction + "000000")[:6]))
    return parsed


def _parse_revision(path: Path, old_id: str) -> tuple[Entry, datetime]:
    base = path.stem
    separator = base.find(".")
    if separator <= 0 or separator == len(base) - 1:
        raise ValueError("revision 文件名不是 <id>.<时间戳>.md")
    file_id = base[:separator]
    revision_at = _parse_revision_time(base[separator + 1 :])
    entry = _parse_entry(path, old_id)
    if entry.id != file_id:
        raise ValueError("revision 的 id 与文件名不一致")
    if entry.updated_at is None:
        entry.updated_at = revision_at
    return entry, revision_at


def _parse_entry(path: Path, old_id: str) -> Entry:
    entry = decode_entry(path.read_bytes(), strict=True)
    if not entry.id:
        raise ValueError("记忆条目缺少 id")
    if entry.kind not in KINDS:
        raise ValueError("kind 不是 entity/point")
    if entry.scope and entry.scope != old_id:
        raise ValueError("条目的 scope 与会话目录不一致")
    return entry


def _inspect_index(path: Path) -> bool:
    """``.index.json`` 只做一次可读性检查；任何问题都不影响导入。"""
    try:
        json.loads(path.read_text(encoding="utf-8-sig"))
        return True
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False


def _import_conversation(
    store: MemoryStore | None,
    directory: Path,
    old_id: str,
    new_id: str,
    report: ImportReport,
) -> None:
    current: dict[tuple[str, str], Entry] = {}
    revisions: dict[tuple[str, str, str], tuple[Entry, datetime]] = {}

    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(directory).as_posix()
        if path.name == ".index.json":
            _inspect_index(path)
            report.ignored += 1
            continue
        if path.suffix.lower() != ".md":
            report.ignored += 1
            continue

        if relative.startswith("entities/"):
            expected_kind = "entity"
        elif relative.startswith("points/"):
            expected_kind = "point"
        elif relative.startswith("revisions/"):
            try:
                entry, revision_at = _parse_revision(path, old_id)
            except (ValueError, FrontmatterError, OSError):
                report.skipped += 1
                continue
            key = (entry.kind, entry.id, revision_at.isoformat())
            if key in revisions:
                report.skipped += 1
                continue
            revisions[key] = (entry, revision_at)
            report.revisions += 1
            continue
        else:
            report.ignored += 1
            continue

        try:
            entry = _parse_entry(path, old_id)
        except (ValueError, FrontmatterError, OSError):
            report.skipped += 1
            continue
        if entry.kind != expected_kind or entry.id != path.stem:
            report.skipped += 1
            continue
        key = (entry.kind, entry.id)
        previous = current.get(key)
        if previous is not None:
            report.skipped += 1
            previous_updated = previous.effective_updated_at()
            entry_updated = entry.effective_updated_at()
            if previous_updated is None or (
                entry_updated is not None and entry_updated > previous_updated
            ):
                current[key] = entry
            continue
        current[key] = entry
        report.entries += 1

    if store is not None:
        for key in sorted(current):
            store.import_entry(new_id, current[key])
        for key in sorted(revisions):
            entry, revision_at = revisions[key]
            store.import_revision(new_id, entry, revision_at)


def run_import(options: ImportOptions) -> ImportReport:
    """执行一次导入；失败抛异常，成功返回计数。"""
    report = ImportReport()
    source_text = str(options.from_dir or "").strip()
    target_text = str(options.to_dir or "").strip()
    if not source_text or not target_text:
        raise ImportError_("--from 和 --to 都必须提供")
    if options.unmapped_policy not in ("legacy", "keep", "skip"):
        raise ImportError_("--unmapped-policy 必须是 legacy/keep/skip")

    source = Path(source_text)
    if not source.is_dir():
        raise ImportError_(f"--from 不是目录：{source}")
    target = resolve_store_root(target_text)
    _ensure_outside_source(source, target)

    mapping = _load_mapping(options)
    store = None if options.dry_run else MemoryStore(target)

    seen_scopes: set[str] = set()
    for child in sorted(source.iterdir(), key=lambda path: path.name):
        if not child.is_dir():
            report.ignored += 1
            continue
        old_id = decode_scope(child.name)
        if old_id is None:
            report.skipped += 1
            continue
        new_id = resolve_scope(old_id, mapping, options.unmapped_policy)
        if new_id is None:
            report.unmapped_conversations += 1
            report.skipped += 1
            continue
        if new_id in seen_scopes:
            raise ImportError_(f"映射把多个旧会话指向同一个新 scope：{new_id}")
        seen_scopes.add(new_id)

        before_entries = report.entries
        _import_conversation(store, child, old_id, new_id, report)
        report.conversations += 1
        if not mapping.get(old_id):
            report.unmapped_conversations += 1
            report.unmapped_entries += report.entries - before_entries

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导入旧版记忆快照（只读源目录）")
    parser.add_argument("--from", dest="from_dir", required=True, help="旧快照的 memory 根目录")
    parser.add_argument("--to", dest="to_dir", required=True, help="插件数据目录；store 写到其下 memory/")
    parser.add_argument(
        "--conversation-map",
        "--map",
        dest="conversation_map",
        default="",
        help="conversation-map.json 路径",
    )
    parser.add_argument(
        "--scope-map",
        dest="scope_map",
        default="",
        help="内联映射：JSON 对象/数组，或每行 旧ID=unified_msg_origin",
    )
    parser.add_argument(
        "--unmapped-policy",
        choices=("legacy", "keep", "skip"),
        default="legacy",
        help="未映射旧会话的处理方式（默认 legacy:<旧ID>）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写文件")
    args = parser.parse_args(argv)

    try:
        report = run_import(
            ImportOptions(
                from_dir=args.from_dir,
                to_dir=args.to_dir,
                scope_map=parse_scope_map(args.scope_map),
                scope_map_file=args.conversation_map,
                unmapped_policy=args.unmapped_policy,
                dry_run=args.dry_run,
            )
        )
    except (ImportError_, ScopeMapError, OSError) as exc:
        print(f"import failed: {exc}", file=sys.stderr)
        return 2
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
