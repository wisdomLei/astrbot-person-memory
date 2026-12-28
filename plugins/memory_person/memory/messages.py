"""消息归档只读/兼容写入：按 scope / 天写 JSONL，永久保留。

目录布局::

    <messages_root>/<hex(scope)>/<YYYY-MM-DD>.jsonl

每行一条消息（UTF-8 JSON），字段至少包含：

- ``at``：带时区偏移的 ISO 时间；
- ``ts``：Unix 秒（排序用）；
- ``scope``：unified_msg_origin；
- ``sender_id`` / ``sender_name``；
- ``message_id``：平台消息 ID（自己发出的消息没有平台 ID 时为空）；
- ``text``：纯文本或富媒体占位摘要（``[图片]`` / ``[文件 名称]`` / ``[引用 …]``）；
- ``direction``：``in`` / ``out``；
- ``at_bot``：是否 @ 了机器人；
- ``types``：消息链里出现的组件类型。

设计约定：**消息归档永久保留**，不做 TTL 自动删除。按 scope / 天分文件只是
方便以后手工清理。这里刻意不提供 cleanup 方法；消息采集由 ``message_archive``
插件负责，本模块保留读取与兼容写入。
"""

from __future__ import annotations

import json
import threading
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from .scope import scope_equivalent
from .store import encode_scope

_IN_TEXT = {
    "Plain": "",
    "Image": "[图片]",
    "Record": "[语音]",
    "Video": "[视频]",
    "Face": "[表情]",
    "Json": "[应用消息]",
    "Forward": "[合并转发]",
    "Nodes": "[合并转发]",
    "Node": "[合并转发]",
    "File": "[文件]",
    "Unknown": "[不支持的消息类型]",
}

_TYPE_NAMES = {
    "Plain": "text",
    "Image": "image",
    "Record": "voice",
    "Video": "video",
    "Face": "emoji",
    "Json": "app",
    "Forward": "forward",
    "Nodes": "forward",
    "Node": "forward",
    "File": "file",
    "At": "at",
    "AtAll": "at",
    "Reply": "reply",
}


def _component_type(component: object) -> str:
    return type(component).__name__


def render_chain(chain: Iterable[Any] | None, self_id: str = "") -> tuple[str, bool, list[str]]:
    """把消息链渲染成可读文本，同时返回是否 @ 机器人与组件类型列表。

    不导入 AstrBot，按组件类名判断，方便在纯 Python 单测里构造假组件。
    """
    if not chain:
        return "", False, []
    parts: list[str] = []
    at_bot = False
    types: list[str] = []
    pending_quote = ""
    for component in chain:
        name = _component_type(component)
        kind = _TYPE_NAMES.get(name)
        if kind and kind not in types:
            types.append(kind)

        if name == "Plain":
            parts.append(str(getattr(component, "text", "") or ""))
        elif name in ("At", "AtAll"):
            qq = str(getattr(component, "qq", "") or "")
            label = str(getattr(component, "name", "") or "")
            if name == "AtAll" or qq == "all":
                parts.append("@全体成员")
            else:
                if self_id and qq == str(self_id):
                    at_bot = True
                    parts.append("@机器人")
                else:
                    parts.append(f"@{label or qq}")
        elif name == "Reply":
            sender = str(getattr(component, "sender_nickname", "") or "").strip()
            quoted = str(getattr(component, "message_str", "") or "").strip()
            if quoted:
                prefix = f"{sender}：" if sender else ""
                pending_quote = f"[引用 {prefix}{quoted}]"
        elif name == "File":
            filename = str(getattr(component, "name", "") or "").strip()
            parts.append(f"[文件 {filename}]" if filename else "[文件]")
        elif name == "Image":
            parts.append("[图片]")
        elif name == "Record":
            parts.append("[语音]")
        elif name == "Video":
            parts.append("[视频]")
        elif name in _IN_TEXT:
            parts.append(_IN_TEXT[name])
        else:
            parts.append("")
    body = "".join(part for part in parts if part).strip()
    if pending_quote:
        body = f"{pending_quote} {body}".strip()
    return body, at_bot, types


def _event_time(event: object, now: datetime | None) -> datetime:
    if now is not None:
        return now
    message_obj = getattr(event, "message_obj", None)
    stamp = getattr(message_obj, "timestamp", None)
    try:
        if stamp is not None:
            return datetime.fromtimestamp(float(stamp), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    return datetime.now(timezone.utc)


def _day_of(moment: datetime, tz: timezone | Any) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(tz).strftime("%Y-%m-%d")


def inbound_record(
    event: object,
    *,
    tz: Any,
    now: datetime | None = None,
    self_id: str | None = None,
) -> dict[str, Any] | None:
    """把一条入站消息转成 JSONL 记录；没有可读文本时返回 None。"""
    message_obj = getattr(event, "message_obj", None)
    chain = getattr(message_obj, "message", None)
    resolved_self = self_id
    if resolved_self is None:
        getter = getattr(event, "get_self_id", None)
        resolved_self = getter() if callable(getter) else ""
    text, at_bot, types = render_chain(chain, str(resolved_self or ""))
    if not text.strip():
        return None

    sender_id = ""
    sender_name = ""
    get_id = getattr(event, "get_sender_id", None)
    get_name = getattr(event, "get_sender_name", None)
    if callable(get_id):
        sender_id = str(get_id() or "")
    if callable(get_name):
        sender_name = str(get_name() or "")

    moment = _event_time(event, now)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(tz)
    return {
        "at": local.isoformat(timespec="seconds"),
        "ts": local.timestamp(),
        "day": local.strftime("%Y-%m-%d"),
        "scope": str(getattr(event, "unified_msg_origin", "") or "").strip(),
        "sender_id": sender_id,
        "sender_name": sender_name,
        "message_id": str(getattr(message_obj, "message_id", "") or ""),
        "text": text,
        "direction": "in",
        "at_bot": at_bot,
        "types": types,
    }


def outbound_record(
    event: object,
    *,
    tz: Any,
    now: datetime | None = None,
    sender_name: str = "机器人",
) -> dict[str, Any] | None:
    """把自己发出的回复记成 ``direction=out``。

    AstrBot 的适配器通常不会把机器人自己的消息重新投递成事件，因此在
    ``after_message_sent`` 钩子里记录本轮实际发出的消息链。
    """
    result = getattr(event, "get_result", None)
    chain = getattr(result(), "chain", None) if callable(result) else None
    self_id = ""
    getter = getattr(event, "get_self_id", None)
    if callable(getter):
        self_id = str(getter() or "")
    text, _, types = render_chain(chain, self_id)
    if not text.strip():
        return None
    moment = _event_time(event, now)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(tz)
    return {
        "at": local.isoformat(timespec="seconds"),
        "ts": local.timestamp(),
        "day": local.strftime("%Y-%m-%d"),
        "scope": str(getattr(event, "unified_msg_origin", "") or "").strip(),
        "sender_id": self_id,
        "sender_name": sender_name,
        "message_id": "",
        "text": text,
        "direction": "out",
        "at_bot": False,
        "types": types,
    }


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


def attachment_path(attachment: Any) -> str:
    """附件可读路径：归档内稳定 ``archive_path`` 优先，旧记录回退 ``path``/``file``。"""
    if not isinstance(attachment, dict):
        return ""
    archived = str(attachment.get("archive_path") or "").strip()
    if archived:
        return archived
    path = str(attachment.get("path") or "").strip()
    if path:
        return path
    raw = str(attachment.get("file") or "").strip()
    if raw.lower().startswith("file://"):
        raw = raw[7:]
    elif "://" in raw or raw.lower().startswith(("base64:", "data:")):
        return ""
    raw = raw.lstrip("/") if len(raw) > 2 and raw[0] == "/" and raw[2] == ":" else raw
    return raw


def record_attachment_paths(
    record: Any, *, kinds: Iterable[str] | None = None
) -> list[str]:
    """一条消息里满足 kind 条件的附件可读路径（``archive_path`` 优先）。"""
    if not isinstance(record, dict):
        return []
    wanted = {str(item).strip().lower() for item in kinds} if kinds else None
    attachments = record.get("attachments")
    if not isinstance(attachments, list):
        return []
    result: list[str] = []
    for attachment in attachments:
        if not isinstance(attachment, dict):
            continue
        kind = str(attachment.get("kind") or "").strip().lower()
        if wanted is not None and kind not in wanted:
            continue
        path = attachment_path(attachment)
        if path and path not in result:
            result.append(path)
    return result


class MessageStore:
    """按 scope / 天读取（可选旧目录回退）消息；只做文件 IO。

    写入入口已经迁到 ``message_archive``；这里保留 ``append`` 仅供测试与
    旧工具使用。``root`` 通常是 message_archive 的 messages 目录，``fallbacks``
    用于兼容尚未迁移的旧 ``memory_person`` 路径：某天在 root 读不到记录时
    依次回退到 fallbacks 查找。
    """

    def __init__(
        self,
        root: str | Path,
        fallbacks: Iterable[str | Path] | None = None,
    ) -> None:
        self.root = Path(root)
        self.fallbacks: list[Path] = []
        seen = {str(self.root)}
        for item in fallbacks or []:
            path = Path(item)
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            self.fallbacks.append(path)
        self._lock = threading.Lock()

    def _roots(self) -> list[Path]:
        return [self.root, *self.fallbacks]

    # ---------- 路径 ----------

    def scope_dir(self, scope: str) -> Path:
        return self.root / encode_scope(scope)

    def day_path(self, scope: str, day: date | datetime | str) -> Path:
        return self.scope_dir(scope) / f"{parse_day(day)}.jsonl"

    def alias_scopes(self, scope: str) -> list[str]:
        """与逻辑 scope 等价的已存在消息目录（精确 scope 优先）。"""
        scope = (scope or "").strip()
        if not scope:
            return []
        candidates = self.scopes()
        result: list[str] = []
        if scope in candidates:
            result.append(scope)
        for candidate in candidates:
            if candidate == scope:
                continue
            if scope_equivalent(candidate, scope):
                result.append(candidate)
        return result

    def scopes(self) -> list[str]:
        from .store import decode_scope

        result: list[str] = []
        seen: set[str] = set()
        for base in self._roots():
            if not base.is_dir():
                continue
            try:
                items = sorted(base.iterdir(), key=lambda path: path.name)
            except OSError:
                continue
            for item in items:
                if not item.is_dir():
                    continue
                decoded = decode_scope(item.name)
                if decoded is not None and decoded not in seen:
                    seen.add(decoded)
                    result.append(decoded)
        return sorted(result)

    def days(self, scope: str) -> list[str]:
        days: set[str] = set()
        aliases = self.alias_scopes(scope) or [scope]
        for base in self._roots():
            for alias in aliases:
                directory = base / encode_scope(alias)
                if not directory.is_dir():
                    continue
                try:
                    for path in directory.glob("*.jsonl"):
                        if path.is_file() and len(path.stem) == 10:
                            days.add(path.stem)
                except OSError:
                    continue
        return sorted(days)

    # ---------- 写 ----------

    def append(self, scope: str, record: dict[str, Any]) -> Path | None:
        """追加一条消息；scope 或文本为空时跳过。"""
        scope = (scope or "").strip()
        text = str(record.get("text") or "").strip()
        if not scope or not text:
            return None
        day = parse_day(str(record.get("day") or record.get("at") or ""))
        record = dict(record)
        record["scope"] = scope
        record["day"] = day
        path = self.day_path(scope, day)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
        return path

    # ---------- 读 ----------

    def read_day(self, scope: str, day: date | datetime | str) -> list[dict[str, Any]]:
        """优先读 archive 目录；当天读不到时按顺序回退旧目录。

        同一逻辑会话的等价旧 scope（旧 UMO / unique_session 变体）会合并读取，
        并按时间排序、按平台消息 ID 去重。
        """
        day_text = parse_day(day)
        aliases = self.alias_scopes(scope) or [scope]
        for base in self._roots():
            records: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for alias in aliases:
                path = base / encode_scope(alias) / f"{day_text}.jsonl"
                for record in self._read_file(path):
                    message_id = str(record.get("message_id") or "").strip()
                    if message_id:
                        if message_id in seen_ids:
                            continue
                        seen_ids.add(message_id)
                    records.append(record)
            if records:
                records.sort(
                    key=lambda item: (
                        float(item.get("ts") or 0),
                        str(item.get("message_id") or ""),
                    )
                )
                return records
        return []

    @staticmethod
    def _read_file(path: Path) -> Iterator[dict[str, Any]]:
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
                    if isinstance(record, dict) and str(record.get("text") or "").strip():
                        yield record
        except OSError:
            return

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
        return bool(self.read_day(scope, day))

    def find_message(
        self, scope: str, message_ids: str | Iterable[str]
    ) -> dict[str, Any] | None:
        """按平台消息 ID 查一条消息（主归档目录优先，再回退旧目录）。

        证据回查复用与 ``read_day`` 相同的根目录顺序：先在主归档目录所有
        日期里找（新日期优先），找不到再依次查 fallback 目录。坏行与读失败
        静默跳过。
        """
        if isinstance(message_ids, str):
            targets = {message_ids.strip()} - {""}
        else:
            targets = {str(item).strip() for item in message_ids if str(item).strip()}
        if not targets:
            return None
        aliases = self.alias_scopes(scope) or [scope]
        for base in self._roots():
            for alias in aliases:
                directory = base / encode_scope(alias)
                if not directory.is_dir():
                    continue
                try:
                    paths = sorted(
                        (path for path in directory.glob("*.jsonl") if path.is_file()),
                        key=lambda path: path.stem,
                        reverse=True,
                    )
                except OSError:
                    continue
                for path in paths:
                    for record in self._read_file(path):
                        if str(record.get("message_id") or "").strip() in targets:
                            return record
        return None

    def bytes_size(self, scope: str) -> int:
        total = 0
        aliases = self.alias_scopes(scope) or [scope]
        seen: set[str] = set()
        for base in self._roots():
            for alias in aliases:
                directory = base / encode_scope(alias)
                if not directory.is_dir():
                    continue
                try:
                    paths = list(directory.glob("*.jsonl"))
                except OSError:
                    continue
                for path in paths:
                    if not path.is_file():
                        continue
                    try:
                        key = str(path.resolve())
                    except OSError:
                        key = str(path.absolute())
                    if key in seen:
                        continue
                    seen.add(key)
                    try:
                        total += path.stat().st_size
                    except OSError:
                        continue
        return total


def transcript_lines(records: Iterable[dict[str, Any]]) -> str:
    """把消息记录拼成抽取提示词里的「[HH:MM] 昵称（wxid） => 内容」。"""
    lines: list[str] = []
    for record in records:
        text = str(record.get("text") or "").strip()
        if not text:
            continue
        moment = str(record.get("at") or "")
        clock = moment[11:16] if len(moment) >= 16 and moment[10] == "T" else ""
        name = str(record.get("sender_name") or "").strip()
        sender = str(record.get("sender_id") or "").strip()
        if name and sender:
            label = f"{name}（{sender}）"
        else:
            label = name or sender
        lines.append(f"[{clock or '--:--'}] {label} => {text}")
    return "\n".join(lines) + ("\n" if lines else "")


def local_day(moment: datetime | None, tz: Any) -> date:
    """某一时刻在指定时区里的日期。"""
    if moment is None:
        moment = datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(tz).date()


def day_bounds(day: date, tz: Any) -> tuple[datetime, datetime]:
    """某天在指定时区里的起点/终点（终点为次日零点）。"""
    start = datetime.combine(day, time.min, tzinfo=tz)
    end = datetime.combine(day, time.max, tzinfo=tz)
    return start, end
