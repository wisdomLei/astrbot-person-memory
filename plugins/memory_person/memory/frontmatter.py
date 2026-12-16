"""markdown + frontmatter 编解码。

格式与旧版记忆库一致：``---`` 包住 YAML 风格的 frontmatter，
但值其实是 JSON（字符串带引号、数组是 JSON 数组、int/bool 裸写），正文在
第二个 ``---`` 之后。这样旧快照可以逐字节读取，新写入也能被旧工具读回。
"""

from __future__ import annotations

import json
from typing import Any

from .model import Entry, Relation, parse_time


class FrontmatterError(ValueError):
    """文件不是合法的记忆 markdown。"""


def split_frontmatter(raw: bytes | str) -> tuple[str, str]:
    """返回 (frontmatter, body)；格式错误抛 FrontmatterError。"""
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FrontmatterError("记忆文件不是 UTF-8") from exc
    else:
        text = raw
    if text.startswith("﻿"):
        text = text[1:]
    text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        raise FrontmatterError("记忆文件没有 frontmatter")
    rest = text[len("---\n") :]
    end = rest.find("\n---\n")
    if end >= 0:
        return rest[:end], rest[end + len("\n---\n") :]
    if rest.endswith("\n---"):
        return rest[: -len("\n---")], ""
    raise FrontmatterError("记忆文件 frontmatter 没有结束标记")


def parse_fields(front: str) -> dict[str, str]:
    """把 frontmatter 解析成 key -> 原始值文本；重复 key 后者覆盖。"""
    fields: dict[str, str] = {}
    for line in front.split("\n"):
        if not line:
            continue
        key, separator, value = line.partition(":")
        if not separator or not key:
            continue
        fields[key.strip()] = value.strip()
    return fields


def _string(fields: dict[str, str], key: str, strict: bool) -> str:
    raw = fields.get(key, "")
    if raw in ("", "null"):
        return ""
    try:
        value = json.loads(raw)
    except (ValueError, TypeError) as exc:
        if strict:
            raise FrontmatterError(f"字段 {key} 必须是 JSON 字符串") from exc
        return raw.strip('"').strip("'")
    if not isinstance(value, str):
        if strict:
            raise FrontmatterError(f"字段 {key} 必须是 JSON 字符串")
        return raw.strip('"').strip("'")
    return value


def _strings(fields: dict[str, str], key: str, strict: bool) -> list[str]:
    raw = fields.get(key, "")
    if raw in ("", "null"):
        return []
    try:
        value = json.loads(raw)
    except (ValueError, TypeError) as exc:
        if strict:
            raise FrontmatterError(f"字段 {key} 必须是 JSON 字符串数组") from exc
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        if strict:
            raise FrontmatterError(f"字段 {key} 必须是 JSON 字符串数组")
        return []
    return value


def _bool(fields: dict[str, str], key: str, strict: bool) -> bool:
    raw = fields.get(key, "")
    if raw in ("", "null"):
        return False
    if raw.lower() in ("true", "false"):
        return raw.lower() == "true"
    if strict:
        raise FrontmatterError(f"字段 {key} 必须是 JSON 布尔值")
    return False


def _int(fields: dict[str, str], key: str, strict: bool) -> int:
    raw = fields.get(key, "")
    if raw in ("", "null"):
        return 0
    try:
        return int(raw.strip())
    except ValueError as exc:
        if strict:
            raise FrontmatterError(f"字段 {key} 必须是整数") from exc
        return 0


def _float(fields: dict[str, str], key: str, strict: bool) -> float:
    raw = fields.get(key, "")
    if raw in ("", "null"):
        return 0.0
    try:
        return float(raw.strip())
    except ValueError as exc:
        if strict:
            raise FrontmatterError(f"字段 {key} 必须是数字") from exc
        return 0.0


def _time(fields: dict[str, str], key: str, strict: bool) -> Any:
    raw = fields.get(key, "")
    if raw in ("", "null"):
        return None
    value = parse_time(_string(fields, key, strict))
    if value is None and strict:
        raise FrontmatterError(f"字段 {key} 不是合法的 RFC3339 时间")
    return value


def _relations(fields: dict[str, str], key: str, strict: bool) -> list[Relation]:
    raw = fields.get(key, "")
    if raw in ("", "null"):
        return []
    try:
        value = json.loads(raw)
    except (ValueError, TypeError) as exc:
        if strict:
            raise FrontmatterError(f"字段 {key} 必须是 JSON 数组") from exc
        return []
    if not isinstance(value, list):
        if strict:
            raise FrontmatterError(f"字段 {key} 必须是 JSON 数组")
        return []
    result: list[Relation] = []
    for item in value:
        relation = Relation.from_dict(item)
        if relation is None:
            if strict:
                raise FrontmatterError(f"字段 {key} 的元素必须含 to/kind")
            continue
        result.append(relation)
    return result


def decode_entry(raw: bytes | str, strict: bool = False) -> Entry:
    """解析一个记忆文件。``strict=True`` 用于导入器，字段不合法会报错。"""
    front, body = split_frontmatter(raw)
    fields = parse_fields(front)
    entry = Entry(
        id=_string(fields, "id", strict),
        kind=_string(fields, "kind", strict),
        type=_string(fields, "type", strict),
        name=_string(fields, "name", strict),
        aliases=_strings(fields, "aliases", strict),
        keys=_strings(fields, "keys", strict),
        summary=_string(fields, "summary", strict),
        content=body.strip(),
        tags=_strings(fields, "tags", strict),
        participants=_strings(fields, "participants", strict),
        entity_ids=_strings(fields, "entity_ids", strict),
        relations=_relations(fields, "relations", strict),
        merged_into=_string(fields, "merged_into", strict),
        review=_string(fields, "review", strict),
        review_note=_string(fields, "review_note", strict),
        review_patch=_string(fields, "review_patch", strict),
        checked_at=_time(fields, "checked_at", strict),
        stale_after=_time(fields, "stale_after", strict),
        failed_checks=_int(fields, "failed_checks", strict),
        pinned=_bool(fields, "pinned", strict),
        confidence=_float(fields, "confidence", strict),
        source=_string(fields, "source", strict),
        author=_string(fields, "author", strict),
        scope=_string(fields, "scope", strict),
        evidence=_int(fields, "evidence", strict),
        created_at=_time(fields, "created_at", strict),
        updated_at=_time(fields, "updated_at", strict),
        archived=_bool(fields, "archived", strict),
    )
    if entry.updated_at is None:
        entry.updated_at = entry.created_at
    return entry


def _write_scalar(lines: list[str], key: str, value: str) -> None:
    lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")


def _write_list(lines: list[str], key: str, values: list[str]) -> None:
    lines.append(f"{key}: {json.dumps(values, ensure_ascii=False)}")


def _write_time(lines: list[str], key: str, value: Any) -> None:
    from .model import format_time

    _write_scalar(lines, key, format_time(value))


def encode_entry(entry: Entry) -> bytes:
    """把 Entry 编码成与旧格式一致的 markdown 字节串。"""
    lines: list[str] = ["---"]
    _write_scalar(lines, "id", entry.id)
    _write_scalar(lines, "kind", entry.kind)
    _write_scalar(lines, "type", entry.type)
    _write_scalar(lines, "name", entry.name)
    _write_list(lines, "aliases", list(entry.aliases))
    if entry.keys:
        _write_list(lines, "keys", list(entry.keys))
    _write_scalar(lines, "summary", entry.summary)
    _write_list(lines, "tags", list(entry.tags))
    _write_list(lines, "participants", list(entry.participants))
    if entry.entity_ids:
        _write_list(lines, "entity_ids", list(entry.entity_ids))
    if entry.relations:
        encoded = [relation.to_dict() for relation in entry.relations]
        lines.append(f"relations: {json.dumps(encoded, ensure_ascii=False)}")
    if entry.merged_into:
        _write_scalar(lines, "merged_into", entry.merged_into)
    if entry.review:
        _write_scalar(lines, "review", entry.review)
    if entry.review_note:
        _write_scalar(lines, "review_note", entry.review_note)
    if entry.review_patch:
        _write_scalar(lines, "review_patch", entry.review_patch)
    if entry.checked_at is not None:
        _write_time(lines, "checked_at", entry.checked_at)
    if entry.stale_after is not None:
        _write_time(lines, "stale_after", entry.stale_after)
    if entry.failed_checks > 0:
        lines.append(f"failed_checks: {int(entry.failed_checks)}")
    if entry.pinned:
        lines.append("pinned: true")
    if entry.confidence > 0:
        lines.append(f"confidence: {entry.confidence:.3f}")
    if entry.source:
        _write_scalar(lines, "source", entry.source)
    _write_scalar(lines, "author", entry.author)
    _write_scalar(lines, "scope", entry.scope)
    lines.append(f"evidence: {int(entry.evidence)}")
    _write_time(lines, "created_at", entry.created_at)
    _write_time(lines, "updated_at", entry.updated_at)
    lines.append(f"archived: {'true' if entry.archived else 'false'}")
    lines.append("---")
    lines.append("")
    text = "\n".join(lines) + "\n" + entry.content + "\n"
    return text.encode("utf-8")
