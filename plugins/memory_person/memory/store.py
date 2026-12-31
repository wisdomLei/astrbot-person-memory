"""markdown 记忆库的读写。

目录布局与旧版 markdown 记忆库一致::

    <store_root>/<hex(scope)>/
        entities/<id>.md
        points/<YYYYMMDD>/<id>.md
        revisions/<id>.<时间戳>.md
        extract/<YYYY-MM-DD>
        log.jsonl
        .index.json          # 派生索引，本插件不读也不写

``scope`` 是 AstrBot 的 ``unified_msg_origin``（或导入时映射出的 legacy
scope）。目录名用 hex 编码，因此任意群号/会话 ID 都是路径安全的。
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import logging
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from .frontmatter import FrontmatterError, decode_entry, encode_entry
from .ids import new_id
from .index import ScopeIndex
from .resolve import is_prefixed_wxid, is_strong_key
from .scope import (
    SCOPE_MODE_CANONICAL,
    SCOPE_MODE_UMO,
    canonical_scope_key,
    scope_equivalent,
)
from .model import (
    KIND_ENTITY,
    KIND_POINT,
    KINDS,
    MAX_ALIASES,
    MAX_CONTENT_RUNES,
    MAX_ENTITY_CONTENT_RUNES,
    MAX_ENTITIES,
    MAX_NAME_RUNES,
    MAX_REVISIONS,
    MAX_SUMMARY_RUNES,
    REVIEW_CONFLICT,
    REVIEW_STATES,
    UTC,
    Entry,
    Relation,
    WriteInput,
    clamp_confidence,
    clean_list,
    clean_relations,
    format_time,
    limit_runes,
    merge_relations,
    normalize_review,
    sanitize_id,
    slug,
    utc_now,
)

REVISION_STAMP = "%Y%m%dT%H%M%S"

# 旧 scope 目录（等价别名）完整迁移到稳定逻辑键目录后写入目标目录的标记。
# 读取时若旧目录内容指纹仍与标记一致（只 stat 不读正文），就不再重读旧目录；
# 文件增删改都会让指纹失配，自动回退到合并读取，保证不漏读。
LEGACY_MARKER_FILENAME = ".legacy-migrated.json"
LEGACY_MARKER_VERSION = 1
ENTRY_SUBDIRS = ("entities", "points")
AUX_SUBDIRS = ("revisions", "extract")

logger = logging.getLogger("memory_person.store")


def _subdirs_signature(scope_dir: Path, subdirs: tuple[str, ...]) -> dict:
    """目录内容指纹：相对路径 + 大小 + mtime，只 stat 不读正文。"""
    digest = hashlib.sha256()
    files = 0
    base = str(scope_dir)
    for sub in subdirs:
        directory = scope_dir / sub
        if not directory.is_dir():
            continue
        stack = [str(directory)]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as iterator:
                    entries = sorted(iterator, key=lambda item: item.name)
            except OSError:
                continue
            for item in entries:
                try:
                    if item.is_dir(follow_symlinks=False):
                        stack.append(item.path)
                        continue
                    if not item.is_file(follow_symlinks=False):
                        continue
                    info = item.stat(follow_symlinks=False)
                except OSError:
                    continue
                relative = item.path[len(base) :].lstrip("\\/").replace(os.sep, "/")
                digest.update(
                    f"{relative}\t{info.st_size}\t{info.st_mtime_ns}\n".encode("utf-8")
                )
                files += 1
    return {"files": files, "sha256": digest.hexdigest()}


def _count_scope_entry_files(scope_dir: Path) -> int:
    """统计一个 scope 目录下 entities/points 的 .md 文件数（只遍历不读正文）。"""
    total = 0
    for sub in ENTRY_SUBDIRS:
        directory = scope_dir / sub
        if not directory.is_dir():
            continue
        for _, _, names in os.walk(directory):
            total += sum(1 for name in names if name.endswith(".md"))
    return total

# 同一进程里可能有多个 MemoryStore 指向同一个根目录（测试、管理页与摘要可能
# 各建一个实例）：版本号按解析后的根目录共享，任一份写入都会让所有实例的
# 缓存失效。
_ROOT_VERSIONS: dict[str, dict[str, int]] = {}
_ROOT_VERSIONS_LOCK = threading.Lock()


def _synchronized(method):
    """让实例方法在 store 自己的 RLock 下执行（可重入，支持方法间相互调用）。"""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class StoreError(RuntimeError):
    """存储层错误。"""


class EntityLimitError(StoreError):
    """一个 scope 的实体档案已达上限。"""


def encode_scope(scope: str) -> str:
    return scope.strip().encode("utf-8").hex()


def decode_scope(name: str) -> str | None:
    """把目录名解码回 scope；非法目录名返回 None。"""
    if not name or len(name) % 2:
        return None
    try:
        raw = bytes.fromhex(name)
    except ValueError:
        return None
    if not raw:
        return None
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in decoded):
        return None
    return decoded


def point_id_day(point_id: str) -> str | None:
    """``pt-YYYYMMDD-...`` 里携带的归档日期。"""
    if len(point_id) < 13 or not point_id.startswith("pt-") or point_id[11] != "-":
        return None
    day = point_id[3:11]
    if not day.isdigit():
        return None
    return day


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=".write-", dir=str(path.parent))
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            try:
                os.remove(temp_name)
            except OSError:
                pass


class MemoryStore:
    """一个 store 根目录。只做文件读写，不含检索排序。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self._lock = threading.RLock()
        try:
            root_key = str(self.root.resolve())
        except OSError:
            root_key = str(self.root.absolute())
        with _ROOT_VERSIONS_LOCK:
            self._versions: dict[str, int] = _ROOT_VERSIONS.setdefault(root_key, {})
        # 按 version 失效的条目快照与 ScopeIndex（lookup 只读快照，不建倒排）。
        self._entries_cache: dict[str, tuple[int, list[Entry]]] = {}
        self._index_cache: dict[str, tuple[int, ScopeIndex]] = {}

    # ---------- scope ----------

    @_synchronized
    def scope_path(self, scope: str) -> Path:
        return self.root / encode_scope(scope)

    @_synchronized
    def equivalent_scopes(self, scope: str) -> list[str]:
        """返回与 ``scope`` 等价的已存在目录（精确 scope 优先，其余按名字排序）。"""
        scope = (scope or "").strip()
        if not scope:
            return []
        result: list[str] = []
        if self.scope_path(scope).is_dir():
            result.append(scope)
        for candidate in self.scopes():
            if candidate == scope:
                continue
            if scope_equivalent(candidate, scope):
                result.append(candidate)
        return result

    @_synchronized
    def scope_exists(self, scope: str) -> bool:
        if not (scope or "").strip():
            return False
        return bool(self.equivalent_scopes(scope))

    @_synchronized
    def scopes(self) -> list[str]:
        if not self.root.is_dir():
            return []
        result: list[str] = []
        for item in sorted(self.root.iterdir(), key=lambda path: path.name):
            if not item.is_dir():
                continue
            decoded = decode_scope(item.name)
            if decoded is not None:
                result.append(decoded)
        return result

    @_synchronized
    def logical_scopes(self, scope_mode: str = SCOPE_MODE_CANONICAL) -> list[str]:
        """按 ``scope_mode`` 归并后的逻辑 scope 列表（不读写别名目录）。"""
        raw = self.scopes()
        if scope_mode == SCOPE_MODE_UMO:
            return raw
        keys = {canonical_scope_key(scope) for scope in raw}
        return sorted(key for key in keys if key)

    @_synchronized
    def migrate_scope(self, scope: str) -> dict:
        """幂等把等价旧 scope 的条目/修订/天标记复制到 ``scope``。

        保留旧目录不删除，目标已存在的条目/修订/标记一律跳过（新数据优先）；
        重复执行不会产生重复文件或覆盖新数据。全部复制完成后在目标目录写
        ``.legacy-migrated.json``（含各旧目录内容指纹）；旧目录指纹未变时，
        再次迁移与读取都直接跳过旧目录。
        """
        scope = (scope or "").strip()
        if not scope:
            raise StoreError("memory scope is empty")
        aliases = [item for item in self.equivalent_scopes(scope) if item != scope]
        migrated = self._valid_migrated_aliases(scope)
        if aliases and migrated is not None and set(aliases) <= set(migrated):
            return {
                "scope": scope,
                "aliases": aliases,
                "copied": 0,
                "skipped": sum(
                    int(record.get("entries", 0)) for record in migrated.values()
                ),
                "revisions": 0,
                "extract": 0,
            }
        copied = skipped = revisions = extract = 0
        processed: dict[str, int] = {}
        read_failed = False
        for alias in aliases:
            alias_dir = self.scope_path(alias)
            if not alias_dir.is_dir():
                continue
            processed_alias = 0
            for sub, kind in (("entities", KIND_ENTITY), ("points", KIND_POINT)):
                directory = alias_dir / sub
                if not directory.is_dir():
                    continue
                for path in sorted(directory.rglob("*.md")):
                    if not path.is_file():
                        continue
                    try:
                        raw = path.read_bytes()
                    except OSError:
                        # 读失败时不写迁移标记，避免下次跳过而永久漏掉这条。
                        read_failed = True
                        continue
                    try:
                        entry = decode_entry(raw, strict=False)
                    except FrontmatterError:
                        continue
                    if entry.kind not in KINDS or (entry.scope and entry.scope != alias):
                        continue
                    entry.scope = alias
                    if not entry.id:
                        entry.id = path.stem
                    if entry.kind != kind:
                        continue
                    processed_alias += 1
                    target_path = self._entry_path(scope, entry)
                    if target_path.exists():
                        skipped += 1
                        continue
                    entry.scope = scope
                    entry.path = str(target_path)
                    _atomic_write(target_path, encode_entry(entry))
                    copied += 1
            processed[alias] = processed_alias
            revision_dir = alias_dir / "revisions"
            if revision_dir.is_dir():
                for path in sorted(revision_dir.iterdir()):
                    if not path.is_file() or not path.name.endswith(".md"):
                        continue
                    target_path = self.scope_path(scope) / "revisions" / path.name
                    if target_path.exists():
                        continue
                    try:
                        revision_entry = decode_entry(path.read_bytes(), strict=False)
                    except (FrontmatterError, OSError):
                        continue
                    revision_entry.scope = scope
                    _atomic_write(target_path, encode_entry(revision_entry))
                    revisions += 1
            extract_dir = alias_dir / "extract"
            if extract_dir.is_dir():
                for path in sorted(extract_dir.iterdir()):
                    if not path.is_file():
                        continue
                    target_path = self.scope_path(scope) / "extract" / path.name
                    if target_path.exists():
                        continue
                    _atomic_write(target_path, path.read_bytes())
                    extract += 1
        if aliases and not read_failed:
            self._write_legacy_marker(scope, aliases, processed)
        if copied or revisions or extract:
            self._bump(scope)
        return {
            "scope": scope,
            "aliases": aliases,
            "copied": copied,
            "skipped": skipped,
            "revisions": revisions,
            "extract": extract,
        }

    def _write_legacy_marker(
        self, scope: str, aliases: list[str], processed: dict[str, int]
    ) -> None:
        records: dict[str, dict] = {}
        for alias in aliases:
            alias_dir = self.scope_path(alias)
            if not alias_dir.is_dir():
                continue
            record = _subdirs_signature(alias_dir, ENTRY_SUBDIRS)
            record["aux"] = _subdirs_signature(alias_dir, AUX_SUBDIRS)
            record["entries"] = int(processed.get(alias, 0))
            records[alias] = record
        payload = {
            "version": LEGACY_MARKER_VERSION,
            "target": scope,
            "written_at": format_time(utc_now()),
            "target_entries": _count_scope_entry_files(self.scope_path(scope)),
            "aliases": records,
        }
        try:
            _atomic_write(
                self.scope_path(scope) / LEGACY_MARKER_FILENAME,
                json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            )
        except OSError as exc:
            logger.warning(
                "memory_person: 写入旧 scope 迁移标记失败 scope=%s error=%s",
                scope,
                exc,
            )

    def _valid_migrated_aliases(
        self, target_scope: str, *, include_aux: bool = True
    ) -> dict[str, dict] | None:
        """目标目录迁移标记中仍与旧目录现状一致的别名记录；不可信返回 None。

        ``include_aux=False`` 时只校验条目目录（entities/points），用于读取路径
        跳过旧目录；``include_aux=True`` 还会校验 revisions/extract，用于迁移
        幂等早退。
        """
        path = self.scope_path(target_scope) / LEGACY_MARKER_FILENAME
        try:
            marker = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (
            not isinstance(marker, dict)
            or marker.get("version") != LEGACY_MARKER_VERSION
            or marker.get("target") != target_scope
            or not isinstance(marker.get("aliases"), dict)
        ):
            return None
        recorded_target = marker.get("target_entries")
        if isinstance(recorded_target, int):
            # 目标目录条目数比迁移完成时少（例如被外部删了文件）：不再跳过旧目录。
            if _count_scope_entry_files(self.scope_path(target_scope)) < recorded_target:
                return None
        result: dict[str, dict] = {}
        for alias, record in marker["aliases"].items():
            if not isinstance(alias, str) or not alias.strip() or not isinstance(record, dict):
                return None
            alias_dir = self.scope_path(alias)
            if not alias_dir.is_dir():
                continue
            current = _subdirs_signature(alias_dir, ENTRY_SUBDIRS)
            if (
                current["files"] != record.get("files")
                or current["sha256"] != record.get("sha256")
            ):
                return None
            if include_aux:
                aux = record.get("aux")
                if not isinstance(aux, dict):
                    return None
                current_aux = _subdirs_signature(alias_dir, AUX_SUBDIRS)
                if (
                    current_aux["files"] != aux.get("files")
                    or current_aux["sha256"] != aux.get("sha256")
                ):
                    return None
            result[alias] = record
        return result

    def _skipped_alias_scopes(self, scope: str, actual_scopes: list[str]) -> set[str]:
        """可跳过的等价旧目录：已被可信标记证明完整迁移进某个稳定目标目录。

        只对「请求的 scope 本身就是带可信标记的稳定目标目录」生效；用旧 UMO 等
        别名键读取时保持原来的合并与优先级语义（同 id 仍按请求键的目录优先）。
        """
        actual_set = set(actual_scopes)
        protected: set[str] = set()
        states: list[dict[str, dict]] = []
        for candidate in actual_scopes:
            # 只认稳定逻辑键目录上的标记，避免等价目录互相跳过。
            if canonical_scope_key(candidate) != candidate:
                continue
            state = self._valid_migrated_aliases(candidate, include_aux=False)
            if state is None:
                continue
            protected.add(candidate)
            states.append(state)
        if (scope or "").strip() not in protected:
            return set()
        skipped: set[str] = set()
        for state in states:
            for alias in state:
                if alias in actual_set and alias not in protected:
                    skipped.add(alias)
        return skipped

    @_synchronized
    def migrate_all_aliases(self) -> dict:
        """启动时把所有旧 UMO scope 幂等迁移到稳定逻辑键。"""
        targets: set[str] = set()
        for scope in self.scopes():
            key = canonical_scope_key(scope)
            if key and key != scope:
                targets.add(key)
        reports: list[dict] = []
        totals = {"copied": 0, "skipped": 0, "revisions": 0, "extract": 0}
        for target in sorted(targets):
            report = self.migrate_scope(target)
            reports.append(report)
            for field in totals:
                totals[field] += report[field]
        return {"scopes": len(reports), "reports": reports, **totals}

    @_synchronized
    def version(self, scope: str) -> int:
        """每次本进程写入都会 +1，供检索快照失效。"""
        scope = (scope or "").strip()
        if not scope:
            return 0
        with _ROOT_VERSIONS_LOCK:
            if scope not in self._versions:
                self._versions[scope] = 0
            return self._versions[scope]

    def _advance_versions(self, scope: str) -> None:
        """推进 scope 及全部等价 scope 的共享版本号（调用方持锁）。"""
        with _ROOT_VERSIONS_LOCK:
            self._versions[scope] = self._versions.get(scope, 0) + 1
            for key in list(self._versions):
                if key == scope:
                    continue
                if scope_equivalent(key, scope):
                    self._versions[key] = self._versions[key] + 1

    @_synchronized
    def _bump(self, scope: str) -> None:
        """整清：推进版本并丢弃全部等价 scope 的条目/索引缓存。"""
        scope = (scope or "").strip()
        if not scope:
            return
        self._advance_versions(scope)
        for cache in (self._entries_cache, self._index_cache):
            for key in list(cache):
                if key == scope or scope_equivalent(key, scope):
                    cache.pop(key, None)

    def _equivalent_cached_keys(self, scope: str) -> list[str]:
        keys: set[str] = set()
        for cache in (self._entries_cache, self._index_cache):
            for key in cache:
                if key == scope or scope_equivalent(key, scope):
                    keys.add(key)
        return list(keys)

    def _after_entry_write(self, scope: str, entry: Entry) -> None:
        """写入/覆盖一条条目后的增量缓存更新（调用方持锁）。

        推进共享版本号（管理页等按 version 失效的缓存照旧生效，其它 MemoryStore
        实例因版本变化在下次读取时整载），但本实例的条目/索引缓存不再整清：
        与写入 scope 精确同名的条目缓存桶按 id 替换/插入并重排，索引缓存丢弃后
        按需从内存条目重建（不重读磁盘）；等价别名的缓存桶直接丢弃（同 id
        优先级与本目录不同，交给下次按需读取，保证与整读结果一致）。
        """
        scope = (scope or "").strip()
        if not scope:
            return
        keys = self._equivalent_cached_keys(scope)
        old_versions = {key: self.version(key) for key in keys}
        self._advance_versions(scope)
        cached = self._entries_cache.get(scope)
        if cached is not None and cached[0] == old_versions.get(scope):
            updated = [item for item in cached[1] if item.id != entry.id]
            updated.append(copy.deepcopy(entry))
            updated.sort(key=self._sort_key)
            self._entries_cache[scope] = (self.version(scope), updated)
        else:
            self._entries_cache.pop(scope, None)
        self._index_cache.pop(scope, None)
        for key in keys:
            if key == scope:
                continue
            self._entries_cache.pop(key, None)
            self._index_cache.pop(key, None)

    def _after_entry_delete(self, scope: str, entry_id: str) -> None:
        """删除条目后的增量缓存更新：所有等价缓存桶移除该 id（调用方持锁）。"""
        scope = (scope or "").strip()
        if not scope:
            return
        keys = set(self._equivalent_cached_keys(scope))
        keys.add(scope)
        old_versions = {key: self.version(key) for key in keys}
        self._advance_versions(scope)
        for key in keys:
            cached = self._entries_cache.get(key)
            if cached is not None and cached[0] == old_versions.get(key):
                self._entries_cache[key] = (
                    self.version(key),
                    [item for item in cached[1] if item.id != entry_id],
                )
            else:
                self._entries_cache.pop(key, None)
            self._index_cache.pop(key, None)

    @_synchronized
    def invalidate(self, scope: str | None = None) -> None:
        """清空条目/索引缓存（不改变版本号），供外部文件变更后强制重读。"""
        if scope is None:
            self._entries_cache.clear()
            self._index_cache.clear()
            return
        scope = (scope or "").strip()
        for cache in (self._entries_cache, self._index_cache):
            for key in list(cache):
                if key == scope or scope_equivalent(key, scope):
                    cache.pop(key, None)

    # ---------- 读 ----------

    def _read_file(self, path: Path, scope: str) -> Entry | None:
        try:
            entry = decode_entry(path.read_bytes(), strict=False)
        except (FrontmatterError, OSError):
            return None
        if entry.kind not in KINDS:
            return None
        if entry.scope and entry.scope != scope:
            # 被复制到错误 scope 的文件绝不能当成本 scope 的记忆返回。
            return None
        entry.scope = scope
        if not entry.id:
            entry.id = path.stem
        entry.path = str(path)
        return entry

    @staticmethod
    def _cache_entry_from_payload(payload: bytes, path: Path, scope: str) -> Entry | None:
        """把刚写入的字节解码成「与整读磁盘完全一致」的缓存条目（时间精度等）。"""
        try:
            decoded = decode_entry(payload, strict=False)
        except FrontmatterError:
            return None
        if decoded.kind not in KINDS:
            return None
        decoded.scope = scope
        if not decoded.id:
            decoded.id = path.stem
        decoded.path = str(path)
        return decoded

    def _walk(self, directory: Path, expected_kind: str, scope: str) -> list[Entry]:
        if not directory.is_dir():
            return []
        result: list[Entry] = []
        for path in sorted(directory.rglob("*.md")):
            if not path.is_file():
                continue
            entry = self._read_file(path, scope)
            if entry is None or entry.kind != expected_kind:
                continue
            result.append(entry)
        return result

    def _load_entries(self, scope: str) -> list[Entry]:
        """从磁盘读取一个逻辑 scope 的全部条目（含归档），按更新时间排序。"""
        scope = (scope or "").strip()
        if not scope:
            return []
        actual_scopes = self.equivalent_scopes(scope)
        if not actual_scopes:
            return []
        skipped_aliases = self._skipped_alias_scopes(scope, actual_scopes)
        merged: dict[str, tuple[int, Entry]] = {}
        for actual in actual_scopes:
            if actual in skipped_aliases:
                continue
            priority = 0 if actual == scope else 1
            scope_path = self.scope_path(actual)
            for sub, expected_kind in (
                ("entities", KIND_ENTITY),
                ("points", KIND_POINT),
            ):
                directory = scope_path / sub
                if not directory.is_dir():
                    continue
                for path in sorted(directory.rglob("*.md")):
                    if not path.is_file():
                        continue
                    entry = self._read_file(path, actual)
                    if entry is None or entry.kind != expected_kind:
                        continue
                    entry.scope = scope
                    previous = merged.get(entry.id)
                    if previous is None:
                        merged[entry.id] = (priority, entry)
                        continue
                    previous_priority, previous_entry = previous
                    if priority < previous_priority or (
                        priority == previous_priority
                        and self._sort_key(entry) < self._sort_key(previous_entry)
                    ):
                        merged[entry.id] = (priority, entry)
        entries = [entry for _, entry in merged.values()]
        entries.sort(key=self._sort_key)
        return entries

    def _cached_entries(self, scope: str) -> list[Entry]:
        """按 version 失效的条目快照（调用方需持有 self._lock）。"""
        scope = (scope or "").strip()
        if not scope:
            return []
        version = self.version(scope)
        cached = self._entries_cache.get(scope)
        if cached is not None and cached[0] == version:
            return cached[1]
        entries = self._load_entries(scope)
        if self.version(scope) == version:
            self._entries_cache[scope] = (version, entries)
        return entries

    @_synchronized
    def list_entries(self, scope: str, include_archived: bool = False) -> list[Entry]:
        """读取一个逻辑 scope 的 entities + points（合并等价旧 scope）。

        精确目录优先；同 ID 在多个等价目录里同时存在时保留新数据，其余旧目录
        只作为回退读取来源。返回的 ``entry.scope`` 统一改写为请求的 scope。
        """
        entries = self._cached_entries(scope)
        if include_archived:
            return list(entries)
        return [entry for entry in entries if not entry.archived]

    @staticmethod
    def _sort_key(entry: Entry) -> tuple[float, str]:
        updated = entry.effective_updated_at()
        stamp = updated.timestamp() if updated else 0.0
        return (-stamp, entry.id)

    @_synchronized
    def get_entry(self, scope: str, entry_id: str) -> Entry | None:
        wanted = sanitize_id(entry_id)
        if not wanted:
            return None
        for entry in self._cached_entries(scope):
            if entry.id == wanted:
                # 返回副本：调用方修改条目后再写回，不会污染共享缓存。
                return copy.deepcopy(entry)
        return None

    # ---------- 写 ----------

    def _entry_path(self, scope: str, entry: Entry) -> Path:
        scope_path = self.scope_path(scope)
        if entry.kind == KIND_ENTITY:
            return scope_path / "entities" / f"{entry.id}.md"
        at = entry.created_at or utc_now()
        day = point_id_day(entry.id) or at.astimezone(UTC).strftime("%Y%m%d")
        return scope_path / "points" / day / f"{entry.id}.md"

    def _find_entry_path(self, scope: str, entry_id: str, kind: str) -> Path | None:
        """在等价旧 scope 目录里找同 ID 条目文件（用于写前保存旧版本）。"""
        wanted = sanitize_id(entry_id)
        if not wanted:
            return None
        for actual in self.equivalent_scopes(scope):
            scope_path = self.scope_path(actual)
            if kind == KIND_ENTITY:
                candidate = scope_path / "entities" / f"{wanted}.md"
                if candidate.is_file():
                    return candidate
                continue
            points = scope_path / "points"
            if not points.is_dir():
                continue
            for path in points.rglob(f"{wanted}.md"):
                if path.is_file():
                    return path
        return None

    @_synchronized
    def write_entry(
        self,
        scope: str,
        entry: Entry,
        keep_revision: bool = True,
        write_log: bool = True,
        touch_updated: bool = True,
    ) -> Entry:
        """正常写入：原子覆盖，覆盖前保存 revision，并追加 log。

        ``touch_updated=False`` 用于复核/挂关系这类只改维护字段的写入：
        保留 ``updated_at`` 的原意（最后一次内容变化）。
        """
        scope = scope.strip()
        if not scope:
            raise StoreError("memory scope is empty")
        entry.kind = entry.kind.lower().strip()
        if entry.kind not in KINDS:
            raise StoreError("memory kind must be entity or point")
        entry.id = sanitize_id(entry.id)
        if not entry.id:
            raise StoreError("memory id is required")
        entry.scope = scope
        now = utc_now()
        if entry.created_at is None:
            entry.created_at = now
        if touch_updated or entry.updated_at is None:
            entry.updated_at = now
        path = self._entry_path(scope, entry)
        if keep_revision:
            previous_path = (
                path if path.exists() else self._find_entry_path(scope, entry.id, entry.kind)
            )
            if previous_path is not None:
                try:
                    self._save_revision(scope, entry, previous_path.read_bytes())
                except OSError as exc:
                    logger.warning(
                        "memory_person: 保存条目修订失败 scope=%s id=%s error=%s",
                        scope,
                        entry.id,
                        exc,
                    )
        payload = encode_entry(entry)
        _atomic_write(path, payload)
        entry.path = str(path)
        cached_entry = self._cache_entry_from_payload(payload, path, scope)
        self._after_entry_write(scope, cached_entry or entry)
        if write_log:
            self._append_log(scope, entry)
        return entry

    @_synchronized
    def import_entry(self, scope: str, entry: Entry) -> Entry:
        """批量导入：字段原样保留，不写 revision、不追加 log。"""
        scope = scope.strip()
        if not scope:
            raise StoreError("memory scope is empty")
        entry.kind = entry.kind.lower().strip()
        if entry.kind not in KINDS:
            raise StoreError("memory kind must be entity or point")
        entry.id = sanitize_id(entry.id)
        if not entry.id:
            raise StoreError("memory id is required")
        entry.scope = scope
        if entry.kind == KIND_POINT and entry.created_at is None:
            # 只用于决定 points/<day>/ 目录；不改写字段。
            entry.created_at = utc_now()
        path = self._entry_path(scope, entry)
        payload = encode_entry(entry)
        _atomic_write(path, payload)
        entry.path = str(path)
        cached_entry = self._cache_entry_from_payload(payload, path, scope)
        self._after_entry_write(scope, cached_entry or entry)
        return entry

    @_synchronized
    def import_revision(self, scope: str, entry: Entry, revision_at: datetime) -> Path:
        """写入一条历史快照，文件名时间戳保留原始 revisionAt。"""
        scope = scope.strip()
        if not scope:
            raise StoreError("memory scope is empty")
        entry.id = sanitize_id(entry.id)
        if not entry.id:
            raise StoreError("memory id is required")
        if revision_at is None:
            raise StoreError("revision time is required")
        if revision_at.tzinfo is None:
            revision_at = revision_at.replace(tzinfo=UTC)
        entry.scope = scope
        stamp = revision_at.astimezone(UTC).strftime(REVISION_STAMP)
        stamp += f".{revision_at.microsecond:06d}000"
        path = self.scope_path(scope) / "revisions" / f"{entry.id}.{stamp}.md"
        _atomic_write(path, encode_entry(entry))
        self._bump(scope)
        return path

    def _save_revision(self, scope: str, entry: Entry, previous: bytes) -> None:
        directory = self.scope_path(scope) / "revisions"
        directory.mkdir(parents=True, exist_ok=True)
        now = utc_now()
        stamp = now.strftime(REVISION_STAMP) + f".{now.microsecond:06d}000"
        path = directory / f"{entry.id}.{stamp}.md"
        path.write_bytes(previous)
        names = sorted(
            item.name
            for item in directory.iterdir()
            if item.name.startswith(entry.id + ".") and item.name.endswith(".md")
        )
        for name in names[:-MAX_REVISIONS] if len(names) > MAX_REVISIONS else []:
            try:
                (directory / name).unlink()
            except OSError:
                pass

    def _append_log(self, scope: str, entry: Entry) -> None:
        path = self.scope_path(scope) / "log.jsonl"
        record = {
            "at": format_time(utc_now()),
            "id": entry.id,
            "kind": entry.kind,
            "action": "write",
            "author": entry.author,
            "evidence": entry.evidence,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning(
                "memory_person: 追加写入日志失败 scope=%s error=%s", scope, exc
            )

    def _append_review_log(
        self,
        scope: str,
        entry: Entry,
        *,
        verdict: str,
        confidence: float,
        reason: str,
    ) -> None:
        path = self.scope_path(scope) / "log.jsonl"
        record = {
            "at": format_time(utc_now()),
            "id": entry.id,
            "kind": entry.kind,
            "action": "review",
            "verdict": verdict,
            "confidence": confidence,
            "reason": limit_runes(reason or "", 200),
            "checked_at": format_time(entry.checked_at),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning(
                "memory_person: 追加复核日志失败 scope=%s id=%s error=%s",
                scope,
                entry.id,
                exc,
            )

    # ---------- 写入链路 ----------

    @_synchronized
    def write_memory(self, scope: str, data: WriteInput, keep_revision: bool = True) -> Entry:
        """写入一条实体或记忆点（覆盖前保存 revision）。

        - 实体：空 summary/content 沿用旧值；aliases/tags/keys 取并集；
          relations 追加去重；merged_into / review / pinned / archived /
          复核维护字段全部保留；``created_at`` 不变。新实体在活跃实体
          （不含归档/合并墓碑）达到 ``MAX_ENTITIES`` 时抛 ``EntityLimitError``。
        - 记忆点：稳定 ID 重跑覆盖同一文件；``created_at`` 按写入时间刷新
          （与旧数据一致），``points/<YYYYMMDD>/`` 取 ID 自带的日期。
        """
        scope = (scope or "").strip()
        if not scope:
            raise StoreError("memory scope is empty")
        kind = (data.kind or "").strip().lower()
        if kind not in KINDS:
            raise StoreError("memory kind must be entity or point")

        name = limit_runes((data.name or "").strip(), MAX_NAME_RUNES)
        summary = limit_runes((data.summary or "").strip(), MAX_SUMMARY_RUNES)
        content = (data.content or "").strip()
        if kind == KIND_ENTITY:
            content = limit_runes(content, MAX_ENTITY_CONTENT_RUNES)
            if not name:
                raise StoreError("entity needs a name")
        else:
            content = limit_runes(content, MAX_CONTENT_RUNES)
            if not content:
                raise StoreError("memory point needs content")

        entry_type = limit_runes((data.type or "").strip().lower(), 40)
        if not entry_type:
            entry_type = "entity" if kind == KIND_ENTITY else "note"

        entry = Entry(
            id=sanitize_id(data.id),
            kind=kind,
            type=entry_type,
            name=name,
            aliases=clean_list(data.aliases, MAX_ALIASES, MAX_NAME_RUNES),
            keys=clean_list(data.keys, MAX_ALIASES, MAX_NAME_RUNES),
            summary=summary,
            content=content,
            tags=clean_list(data.tags, MAX_ALIASES, MAX_NAME_RUNES),
            participants=clean_list(data.participants, MAX_ALIASES, MAX_NAME_RUNES),
            entity_ids=clean_list(data.entity_ids, MAX_ALIASES, 80),
            relations=clean_relations(data.relations),
            review=normalize_review(data.review),
            review_note=limit_runes((data.review_note or "").strip(), 400),
            confidence=clamp_confidence(data.confidence),
            source=limit_runes((data.source or "").strip(), 40),
            evidence=int(data.evidence or 0),
            author=(data.author or "").strip(),
            pinned=bool(data.pinned),
        )
        now = utc_now()
        entry.created_at = now
        entry.updated_at = now

        if kind == KIND_ENTITY:
            if not entry.id:
                entry.id = new_id()
            path = self.scope_path(scope) / "entities" / f"{entry.id}.md"
            if not path.exists():
                # 上限只约束活跃实体：归档 / 合并墓碑（merged_into）不占名额。
                # 计数走条目缓存（按 version 缓存、写后增量维护），不逐个读文件。
                if self._count_active_entities(scope, exclude_id=entry.id) >= MAX_ENTITIES:
                    raise EntityLimitError(
                        f"当前会话的实体档案已达上限 {MAX_ENTITIES}"
                    )
            existing = self._read_file(path, scope) if path.exists() else None
            if existing is not None:
                entry.created_at = existing.created_at or now
                entry.aliases = _union(entry.aliases, existing.aliases)
                entry.tags = _union(entry.tags, existing.tags)
                entry.keys = _union(entry.keys, existing.keys)
                entry.merged_into = existing.merged_into
                if not entry.review:
                    entry.review = existing.review
                    entry.review_note = existing.review_note
                if not entry.entity_ids:
                    entry.entity_ids = list(existing.entity_ids)
                entry.relations = merge_relations(existing.relations, entry.relations)
                entry.checked_at = existing.checked_at
                entry.stale_after = existing.stale_after
                entry.failed_checks = existing.failed_checks
                entry.review_patch = existing.review_patch
                entry.pinned = existing.pinned or entry.pinned
                entry.archived = existing.archived
                if not entry.summary:
                    entry.summary = existing.summary
                if not entry.content:
                    entry.content = existing.content
            if entry.type == "person":
                self._sanitize_person_entry(scope, entry, existing)
        else:
            if not entry.id:
                entry.id = f"pt-{now.astimezone(UTC).strftime('%Y%m%d')}-{new_id()[:12]}"
            # 稳定 ID 自带归档日期；没有则按写入当天的 UTC 日期归档。
            day = point_id_day(entry.id) or now.astimezone(UTC).strftime("%Y%m%d")
            path = self.scope_path(scope) / "points" / day / f"{entry.id}.md"

        entry.path = str(path)
        return self.write_entry(scope, entry, keep_revision=keep_revision)

    def _sanitize_person_entry(
        self, scope: str, entry: Entry, existing: Entry | None
    ) -> None:
        """person 实体不变量：至多一个强 key，别名不带他人 wxid。"""
        subject_key = ""
        if existing is not None:
            existing_strong = _strong_keys(list(existing.keys)) or _strong_keys(
                list(existing.aliases)
            )
            if existing_strong:
                subject_key = existing_strong[0]
        if not subject_key:
            input_strong = _strong_keys(list(entry.keys))
            if input_strong:
                subject_key = input_strong[0]
        keys, aliases, dropped = _clean_person_identity(
            entry.keys, entry.aliases, subject_key
        )
        entry.keys = keys
        entry.aliases = aliases
        if dropped:
            logger.warning(
                "memory_person: 丢弃 person 实体冲突强 key scope=%s id=%s name=%s kept=%s dropped=%s",
                scope,
                entry.id,
                entry.name,
                subject_key or "(none)",
                ",".join(dropped),
            )

    def _count_active_entities(self, scope: str, exclude_id: str = "") -> int:
        """活跃实体档案数（不含 archived / merged_into 墓碑）。

        目录里归档墓碑不迁移也不改名，只在计数时按条目字段排除；走条目缓存，
        避免每次新建实体都扫描/读取整个 entities 目录。
        """
        return sum(
            1
            for entry in self._cached_entries(scope)
            if entry.kind == KIND_ENTITY
            and entry.is_active()
            and (not exclude_id or entry.id != exclude_id)
        )

    @_synchronized
    def open(self, scope: str, entry_id: str) -> Entry | None:
        """按 ID 读取（含归档/墓碑）。"""
        return self.get_entry(scope, entry_id)

    @_synchronized
    def archives(self, scope: str) -> list[Entry]:
        """所有活跃实体档案，最新更新优先。"""
        return [
            entry
            for entry in self.list_entries(scope, include_archived=False)
            if entry.kind == KIND_ENTITY and not entry.merged_into
        ]

    @_synchronized
    def scope_index(self, scope: str) -> ScopeIndex:
        """按 version 缓存的 ScopeIndex；lookup 路径不构建 bigram 倒排。"""
        scope = (scope or "").strip()
        if not scope:
            return ScopeIndex([])
        with self._lock:
            version = self.version(scope)
            cached = self._index_cache.get(scope)
            if cached is not None and cached[0] == version:
                return cached[1]
            index = ScopeIndex(self._cached_entries(scope))
            if self.version(scope) == version:
                self._index_cache[scope] = (version, index)
            return index

    def _scope_index(self, scope: str) -> ScopeIndex:
        return self.scope_index(scope)

    @_synchronized
    def lookup_entity(self, scope: str, keys: list[str]) -> str | None:
        return self._scope_index(scope).lookup_key(keys)

    @_synchronized
    def lookup_name(self, scope: str, entry_type: str, name: str) -> str | None:
        return self._scope_index(scope).lookup_name(entry_type, name)

    @_synchronized
    def candidates(
        self,
        scope: str,
        entry_type: str,
        name: str,
        keys: list[str],
        terms: list[str],
        limit: int = 5,
    ) -> list[dict]:
        return self._scope_index(scope).candidates(
            entry_type, name, keys, terms, limit
        )

    @_synchronized
    def merge(self, scope: str, from_id: str, into_id: str, reason: str = "") -> None:
        """把 ``from_id`` 折进 ``into_id``，保留墓碑并重指向引用。

        与 Go ``Store.Merge`` 一致：只允许实体；拒绝成环；目标若已被合并则
        先沿墓碑找到最终档案；被吸收档案的 relations / entity_ids 全部重指向。
        """
        from_id = sanitize_id(from_id)
        into_id = sanitize_id(into_id)
        if not from_id or not into_id:
            raise StoreError("merge needs two ids")
        if from_id == into_id:
            return
        source = self.open(scope, from_id)
        if source is None:
            raise StoreError(f"merge source {from_id} not found")
        target = self.open(scope, into_id)
        if target is None:
            raise StoreError(f"merge target {into_id} not found")
        if source.kind != KIND_ENTITY or target.kind != KIND_ENTITY:
            raise StoreError("only entity archives can be merged")
        if target.merged_into:
            index = self._scope_index(scope)
            resolved = index.resolve(into_id)
            if resolved is None:
                raise StoreError(f"merge target {into_id} has a broken chain")
            target, into_id = resolved, resolved.id
        if source.merged_into:
            if source.merged_into == into_id:
                return
            raise StoreError(
                f"merge source {from_id} already merged into {source.merged_into}"
            )
        if into_id == from_id:
            raise StoreError("merge would create a cycle")

        now = utc_now()
        target.aliases = _union(target.aliases, source.aliases)
        target.keys = _union(target.keys, source.keys)
        target.tags = _union(target.tags, source.tags)
        target.relations = merge_relations(target.relations, source.relations)
        target.updated_at = now
        self.write_entry(scope, target, keep_revision=True)

        for entry in self.list_entries(scope, include_archived=True):
            if entry.kind == KIND_ENTITY:
                changed = False
                relations: list[Relation] = []
                for relation in entry.relations:
                    if relation.to == from_id:
                        relation = Relation(to=into_id, kind=relation.kind, note=relation.note)
                        changed = True
                    relations.append(relation)
                if changed:
                    entry = copy.deepcopy(entry)
                    entry.relations = merge_relations([], relations)
                    entry.updated_at = now
                    self.write_entry(scope, entry, keep_revision=True)
                continue
            if entry.kind != KIND_POINT or not entry.entity_ids:
                continue
            replaced = _replace_id(entry.entity_ids, from_id, into_id)
            if replaced == entry.entity_ids:
                continue
            entry = copy.deepcopy(entry)
            entry.entity_ids = replaced
            entry.updated_at = now
            self.write_entry(scope, entry, keep_revision=True)

        source.archived = True
        source.merged_into = into_id
        source.review = ""
        source.review_note = limit_runes((reason or "").strip(), 400)
        source.updated_at = now
        self.write_entry(scope, source, keep_revision=True)

    @_synchronized
    def set_relations(self, scope: str, entry_id: str, relations: list[Relation]) -> None:
        """整体替换一个实体的关系边；不生成 revision，不刷新 updated_at 之外的维护字段。"""
        entry_id = sanitize_id(entry_id)
        if not entry_id:
            raise StoreError("relations need an entity id")
        entry = self.open(scope, entry_id)
        if entry is None or entry.kind != KIND_ENTITY:
            raise StoreError(f"relations target {entry_id} is not an entity")
        cleaned = [relation for relation in relations if relation.to != entry_id]
        entry.relations = clean_relations(cleaned)
        entry.updated_at = utc_now()
        self.write_entry(scope, entry, keep_revision=False, write_log=False)

    @_synchronized
    def mark_review(self, scope: str, entry_id: str, kind: str, note: str) -> Entry:
        """把实体放进健康队列（kind 为空表示清除）。只更新维护字段。"""
        entry = self.open(scope, entry_id)
        if entry is None:
            raise StoreError(f"entry {entry_id} not found")
        entry.review = normalize_review(kind)
        entry.review_note = limit_runes((note or "").strip(), 400)
        if entry.review != "conflict":
            entry.review_patch = ""
        entry.checked_at = utc_now()
        return self.write_entry(
            scope, entry, keep_revision=False, write_log=False, touch_updated=False
        )

    @_synchronized
    def apply_review(
        self,
        scope: str,
        entry_id: str,
        verdict: str,
        *,
        confidence: float = 0.0,
        summary_patch: str = "",
        content_patch: str = "",
        reason: str = "",
        valid_days: int = 0,
    ) -> Entry:
        """执行复核状态机（语义对齐 Go ``Store.ApplyReview``，corrected 按群聊策略直接采纳）。

        ``corrected`` 把修正稿直接写入档案（覆盖前保存 revision，管理页可回滚）：
        ``content_patch`` 只改正文，``summary_patch`` 只改摘要；两者都缺才报错，
        仅有 summary 时不会把正文缩成摘要。正文/摘要未变化时只清状态、不记 revision。
        """
        entry = self.open(scope, entry_id)
        if entry is None:
            raise StoreError(f"entry {entry_id} not found")
        if entry.kind != KIND_ENTITY or entry.merged_into:
            raise StoreError("only live entity archives can be reviewed")
        verdict = (verdict or "").strip().lower()
        now = utc_now()
        note = limit_runes((reason or "").strip(), 400)
        entry.checked_at = now
        body_changed = False
        if verdict == "consistent":
            entry.failed_checks = 0
            if entry.review in ("unverified", "stale"):
                entry.review = ""
                entry.review_note = ""
                entry.review_patch = ""
        elif verdict == "corrected":
            new_content = limit_runes(
                (content_patch or "").strip(), MAX_ENTITY_CONTENT_RUNES
            )
            new_summary = limit_runes(
                (summary_patch or "").strip(), MAX_SUMMARY_RUNES
            )
            if not new_content and not new_summary:
                raise StoreError("corrected review needs a patch")
            entry.failed_checks = 0
            entry.review = ""
            entry.review_patch = ""
            entry.review_note = limit_runes(
                f"复核自动修正：{note}" if note else "复核自动修正", 400
            )
            if confidence > 0:
                entry.confidence = clamp_confidence(confidence)
            content_changed = bool(new_content) and new_content != entry.content
            summary_changed = bool(new_summary) and new_summary != entry.summary
            if content_changed:
                entry.content = new_content
            if summary_changed:
                entry.summary = new_summary
            if content_changed or summary_changed:
                entry.author = "review"
                body_changed = True
        elif verdict == "unsupported":
            entry.failed_checks += 1
            base = entry.confidence if entry.confidence > 0 else 0.8
            entry.confidence = clamp_confidence(base * 0.6)
            entry.review = "unverified"
            entry.review_patch = ""
            entry.review_note = note or "证据中找不到档案正文的依据"
            if entry.failed_checks >= 2:
                entry.archived = True
                entry.review_note = limit_runes(
                    entry.review_note + "；连续两次无法在证据中确认，已自动归档", 400
                )
        elif verdict == "time_sensitive":
            days = valid_days if valid_days > 0 else 30
            days = min(days, 365)
            from datetime import timedelta

            entry.stale_after = now + timedelta(days=days)
            entry.failed_checks = 0
            if entry.review == "stale":
                entry.review = ""
                entry.review_note = ""
                entry.review_patch = ""
            if note:
                entry.review_note = note
        else:
            raise StoreError(f"unknown review verdict {verdict!r}")

        if body_changed:
            updated = self.write_entry(scope, entry, keep_revision=True)
        else:
            updated = self.write_entry(
                scope, entry, keep_revision=False, write_log=False, touch_updated=False
            )
        self._append_review_log(
            scope, updated, verdict=verdict, confidence=confidence, reason=note
        )
        return updated

    @_synchronized
    def delete_entry(self, scope: str, entry_id: str) -> None:
        """永久删除一条记忆及其全部 revision（旧接口，等价于 ``delete``）。"""
        self.delete(scope, entry_id)

    # ---------- 控制台写操作 ----------

    @_synchronized
    def edit_body(self, scope: str, entry_id: str, content: str) -> Entry:
        """替换正文并记录 revision；作者记为 console。"""
        entry = self._require_entry(scope, entry_id)
        entry.content = limit_runes((content or "").strip(), MAX_CONTENT_RUNES)
        entry.author = "console"
        return self.write_entry(scope, entry)

    @_synchronized
    def set_archived(self, scope: str, entry_id: str, archived: bool) -> Entry:
        entry = self._require_entry(scope, entry_id)
        entry.archived = bool(archived)
        return self.write_entry(scope, entry)

    @_synchronized
    def delete(self, scope: str, entry_id: str) -> None:
        """永久删除条目及其全部 revision 快照（含等价旧 scope 里的副本）。"""
        scope = (scope or "").strip()
        entry = self._require_entry(scope, entry_id)
        targets = self.equivalent_scopes(scope) or [scope]
        for actual in targets:
            scope_path = self.scope_path(actual)
            for sub in ("entities", "points"):
                directory = scope_path / sub
                if not directory.is_dir():
                    continue
                for path in directory.rglob("*.md"):
                    if not path.is_file() or path.stem != entry.id:
                        continue
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        raise StoreError(f"删除失败：{exc}") from exc
            revision_dir = scope_path / "revisions"
            if revision_dir.is_dir():
                for path in revision_dir.iterdir():
                    name = path.name
                    if (
                        path.is_file()
                        and name.startswith(entry.id + ".")
                        and name.endswith(".md")
                    ):
                        try:
                            path.unlink()
                        except OSError:
                            pass
        self._after_entry_delete(scope, entry.id)

    @_synchronized
    def revisions(self, scope: str, entry_id: str) -> list[str]:
        """返回某个条目的 revision 文件名（合并等价旧 scope），新的在前。"""
        wanted = sanitize_id(entry_id)
        if not wanted:
            return []
        names: set[str] = set()
        for actual in self.equivalent_scopes(scope):
            directory = self.scope_path(actual) / "revisions"
            if not directory.is_dir():
                continue
            for path in directory.iterdir():
                if (
                    path.is_file()
                    and path.name.startswith(wanted + ".")
                    and path.name.endswith(".md")
                ):
                    names.add(path.name)
        return sorted(names, reverse=True)

    @_synchronized
    def restore_revision(self, scope: str, entry_id: str, revision: str) -> Entry:
        """先把当前版本存成 revision，再写回指定快照。"""
        scope = (scope or "").strip()
        wanted = sanitize_id(entry_id)
        revision = (revision or "").strip()
        if (
            not wanted
            or not revision.startswith(wanted + ".")
            or "/" in revision
            or "\\" in revision
            or not revision.endswith(".md")
        ):
            raise StoreError("revision 不合法")
        entry = self._require_entry(scope, wanted)
        source: Path | None = None
        for actual in self.equivalent_scopes(scope):
            candidate = self.scope_path(actual) / "revisions" / revision
            if candidate.is_file():
                source = candidate
                break
        if source is None:
            raise StoreError("revision 不存在")
        try:
            decoded = decode_entry(source.read_bytes(), strict=False)
        except (FrontmatterError, OSError) as exc:
            raise StoreError("revision 不合法") from exc
        decoded.scope = scope
        raw = encode_entry(decoded)
        target_path = self._entry_path(scope, entry)
        previous_path = target_path if target_path.is_file() else Path(entry.path)
        if previous_path.is_file():
            try:
                self._save_revision(scope, entry, previous_path.read_bytes())
            except OSError as exc:
                logger.warning(
                    "恢复 revision 前保存当前快照失败 scope=%s id=%s: %s",
                    scope,
                    entry.id,
                    exc,
                )
        _atomic_write(target_path, raw)
        restored = self._read_file(target_path, scope)
        if restored is not None and restored.id == entry.id:
            entry = restored
            self._after_entry_write(scope, entry)
        else:
            if restored is not None:
                entry = restored
            self._bump(scope)
        return entry

    # ---------- 天标记 ----------

    @_synchronized
    def extracted(self, scope: str, day) -> bool:
        from .messages import parse_day

        text = parse_day(day)
        for actual in self.equivalent_scopes(scope) or [scope]:
            if (self.scope_path(actual) / "extract" / text).is_file():
                return True
        return False

    @_synchronized
    def mark_extracted(self, scope: str, day) -> None:
        from .messages import parse_day

        directory = self.scope_path(scope) / "extract"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / parse_day(day)).write_text(
            format_time(utc_now()) + "\n", encoding="utf-8"
        )

    @_synchronized
    def attach_entity_ids(self, scope: str, entry_id: str, entity_ids: list[str]) -> Entry:
        """替换一条记忆点的归属档案列表。"""
        entry = self._require_entry(scope, entry_id)
        entry.entity_ids = _clean_list(entity_ids, MAX_ALIASES, 80)
        return self.write_entry(scope, entry)

    def _require_entry(self, scope: str, entry_id: str) -> Entry:
        entry = self.get_entry(scope, entry_id)
        if entry is None:
            raise StoreError("记忆不存在")
        return entry

    # ---------- 统计 ----------

    @_synchronized
    def stats(self) -> "StoreStats":
        stats = StoreStats()
        for scope in self.scopes():
            stats.scopes += 1
            scope_path = self.scope_path(scope)
            for sub in ("entities", "points"):
                directory = scope_path / sub
                if directory.is_dir():
                    stats.entries += sum(
                        1 for path in directory.rglob("*.md") if path.is_file()
                    )
            revisions = scope_path / "revisions"
            if revisions.is_dir():
                stats.revisions += sum(
                    1 for path in revisions.rglob("*.md") if path.is_file()
                )
        return stats


class StoreStats:
    """只含计数，不含记忆内容，可以安全写日志。"""

    def __init__(self) -> None:
        self.scopes = 0
        self.entries = 0
        self.revisions = 0

    def __str__(self) -> str:
        return (
            f"scopes={self.scopes} entries={self.entries} "
            f"revisions={self.revisions}"
        )


def _clean_list(values: list[str], max_items: int, max_runes: int) -> list[str]:
    """去空、去重、截断。"""
    result: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        text = limit_runes(str(value).strip(), max_runes)
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
        if len(result) >= max_items:
            break
    return result


def _union(first: list[str], second: list[str]) -> list[str]:
    result = list(first)
    seen = set(first)
    for value in second:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _strong_keys(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values or []:
        text = (value or "").strip()
        if not text or not is_strong_key(text):
            continue
        if any(existing.lower() == text.lower() for existing in result):
            continue
        result.append(text)
    return result


def _clean_person_identity(
    keys: list[str], aliases: list[str], subject_key: str
) -> tuple[list[str], list[str], list[str]]:
    """按主强 key 清洗 person 的 keys/aliases；返回被丢弃的强 key。"""
    subject_lower = (subject_key or "").strip().lower()
    dropped: list[str] = []
    cleaned_keys: list[str] = []
    for key in keys or []:
        text = (key or "").strip()
        if not text:
            continue
        if is_strong_key(text):
            if subject_lower and text.lower() == subject_lower:
                if text not in cleaned_keys:
                    cleaned_keys.append(text)
            else:
                dropped.append(text)
            continue
        if text not in cleaned_keys:
            cleaned_keys.append(text)
    cleaned_aliases: list[str] = []
    for alias in aliases or []:
        text = (alias or "").strip()
        if not text:
            continue
        if is_prefixed_wxid(text):
            continue
        if is_strong_key(text):
            if subject_lower and text.lower() == subject_lower:
                if text not in cleaned_aliases:
                    cleaned_aliases.append(text)
            else:
                dropped.append(text)
            continue
        if text not in cleaned_aliases:
            cleaned_aliases.append(text)
    return cleaned_keys, cleaned_aliases, dropped


def _merge_relations(existing: list[Relation], extra: list[Relation]) -> list[Relation]:
    """保留已有边，追加新边；按 ``to + kind`` 去重。"""
    result: list[Relation] = []
    seen: set[tuple[str, str]] = set()
    for relation in list(existing) + list(extra):
        if not isinstance(relation, Relation):
            relation = Relation.from_dict(relation)  # type: ignore[arg-type]
        if relation is None:
            continue
        to = sanitize_id(relation.to)
        kind = limit_runes((relation.kind or "").strip(), 40)
        if not to or not kind:
            continue
        key = (to, kind)
        if key in seen:
            for index, current in enumerate(result):
                if (current.to, current.kind) == key and not current.note and relation.note:
                    result[index] = Relation(to=to, kind=kind, note=relation.note)
            continue
        seen.add(key)
        result.append(Relation(to=to, kind=kind, note=limit_runes(relation.note or "", 200)))
    return result[:MAX_ALIASES]


def _replace_id(values: list[str], old_id: str, new_id: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value == old_id:
            value = new_id
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result
