"""消息归档的 JSONL 读写。

目录布局::

    <messages_root>/<hex(scope)>/<YYYY-MM-DD>.jsonl

每行一条 UTF-8 JSON，字段与旧 ``memory_person`` 消息副本向后兼容：
``at`` / ``ts`` / ``day`` / ``scope`` / ``sender_id`` / ``sender_name`` /
``message_id`` / ``text`` / ``direction`` / ``at_bot`` / ``types``，新增
``attachments`` 与可选 ``extra``。消息副本永久保留，不提供 cleanup / TTL。
"""

from __future__ import annotations

import json
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator

from .stats_cache import StatsCache, get_stats_cache


def encode_scope(scope: str) -> str:
    return (scope or "").strip().encode("utf-8").hex()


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


def parse_day(value: date | datetime | str) -> str:
    """把日期规范成 ``YYYY-MM-DD``。"""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    text = str(value or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    datetime.strptime(text, "%Y-%m-%d")
    return text


class MessageArchiveStore:
    """按 scope / 天追加与读取归档；只做文件 IO。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self._lock = threading.Lock()
        self.stats_cache: StatsCache = get_stats_cache(self.root)

    # ---------- 路径 ----------

    def scope_dir(self, scope: str) -> Path:
        return self.root / encode_scope(scope)

    def day_path(self, scope: str, day: date | datetime | str) -> Path:
        return self.scope_dir(scope) / f"{parse_day(day)}.jsonl"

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

    def days(self, scope: str) -> list[str]:
        directory = self.scope_dir(scope)
        if not directory.is_dir():
            return []
        return sorted(
            path.stem
            for path in directory.glob("*.jsonl")
            if path.is_file() and len(path.stem) == 10
        )

    # ---------- 写 ----------

    def append(self, scope: str, record: dict[str, Any]) -> Path | None:
        """追加一条归档记录；scope 或文本为空时跳过。"""
        scope = (scope or "").strip()
        text = str(record.get("text") or "").strip()
        if not scope or not text:
            return None
        day = parse_day(str(record.get("day") or record.get("at") or ""))
        record = dict(record)
        record["scope"] = scope
        record["day"] = day
        record.setdefault("attachments", [])
        path = self.day_path(scope, day)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                prev_stat = path.stat()
                prev_size, prev_mtime_ns = prev_stat.st_size, prev_stat.st_mtime_ns
            except OSError:
                prev_size, prev_mtime_ns = 0, 0
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
            # 增量维护统计缓存；失败绝不影响归档写入。
            try:
                self.stats_cache.update_after_append(
                    scope,
                    day,
                    path,
                    record,
                    prev_size=prev_size,
                    prev_mtime_ns=prev_mtime_ns,
                )
            except Exception:  # noqa: BLE001 - 缓存问题不能丢消息
                pass
        return path

    # ---------- 读 ----------

    @staticmethod
    def read_records(path: Path) -> Iterator[dict[str, Any]]:
        """逐行读取 JSONL，坏行与非对象行跳过。"""
        if not path.is_file():
            return
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(record, dict):
                        yield record
        except OSError:
            return

    @classmethod
    def _read_file(cls, path: Path) -> Iterator[dict[str, Any]]:
        for record in cls.read_records(path):
            text = str(record.get("text") or "").strip()
            attachments = record.get("attachments")
            if text or (isinstance(attachments, list) and attachments):
                yield record

    def read_day(self, scope: str, day: date | datetime | str) -> list[dict[str, Any]]:
        return list(self._read_file(self.day_path(scope, day)))

    def iter_range(
        self,
        scope: str,
        start: date | datetime | str,
        end: date | datetime | str,
    ) -> Iterator[dict[str, Any]]:
        """按天升序读回 [start, end] 闭区间；文件内按时间升序。"""
        start_text = parse_day(start)
        end_text = parse_day(end)
        for day in self.days(scope):
            if day < start_text or day > end_text:
                continue
            records = self.read_day(scope, day)
            records.sort(
                key=lambda item: (
                    float(item.get("ts") or 0),
                    str(item.get("message_id") or ""),
                )
            )
            yield from records

    def has_messages(self, scope: str, day: date | datetime | str) -> bool:
        return next(self._read_file(self.day_path(scope, day)), None) is not None

    def bytes_size(self, scope: str) -> int:
        directory = self.scope_dir(scope)
        if not directory.is_dir():
            return 0
        total = 0
        for path in directory.glob("*.jsonl"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError:
                continue
        return total
