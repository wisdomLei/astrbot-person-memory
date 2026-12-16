"""记忆条目的数据模型与字段限额。

字段与旧版记忆库的 ``Entry`` 一一对应，新增字段一律放在末尾，
避免打乱旧数据。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

KIND_ENTITY = "entity"
KIND_POINT = "point"
KINDS = (KIND_ENTITY, KIND_POINT)

TYPES = ("person", "event", "topic", "place", "item")

# 复核标记，语义参考作者本人的 wx-bot。
REVIEW_MERGE = "merge"
REVIEW_UNLINKED = "unlinked"
REVIEW_AMBIGUOUS = "ambiguous"
REVIEW_CONFLICT = "conflict"
REVIEW_UNVERIFIED = "unverified"
REVIEW_STALE = "stale"
REVIEW_DANGLING = "dangling"
REVIEW_THIN = "thin"
REVIEW_KINDS = (
    REVIEW_MERGE,
    REVIEW_UNLINKED,
    REVIEW_AMBIGUOUS,
    REVIEW_CONFLICT,
    REVIEW_UNVERIFIED,
    REVIEW_STALE,
    REVIEW_DANGLING,
    REVIEW_THIN,
)

# 存储层常量，与宿主无关。
MAX_NAME_RUNES = 80
MAX_SUMMARY_RUNES = 300
MAX_CONTENT_RUNES = 8000
MAX_ENTITY_CONTENT_RUNES = 4000
MAX_ALIASES = 20
MAX_REVISIONS = 20
MAX_ENTITIES = 500

UTC = timezone.utc


def utc_now() -> datetime:
    return datetime.now(UTC)


def format_time(value: datetime | None) -> str:
    """RFC3339（秒精度，UTC），与 Go 的 ``time.RFC3339`` 对齐。"""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(raw: str | None) -> datetime | None:
    """解析 RFC3339/RFC3339Nano；空值或非法值返回 None。"""
    if raw is None:
        return None
    text = raw.strip().strip('"').strip("'")
    if not text or text == "null":
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Python 只接受最多 6 位小数，Go 的 Nano 可能有 9 位。
    if "." in text:
        head, _, tail = text.partition(".")
        offset = ""
        for sign in ("+", "-"):
            index = tail.find(sign)
            if index > 0:
                offset = tail[index:]
                tail = tail[:index]
                break
        tail = tail[:6]
        text = f"{head}.{tail}{offset}" if tail else head + offset
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def limit_runes(value: str, limit: int) -> str:
    """按 Unicode 字符数截断，与 Go 的 ``limitRunes`` 行为一致。"""
    if limit <= 0:
        return value
    if len(value) <= limit:
        return value
    return value[:limit]


def normalize_review(value: str) -> str:
    """把任意复核标记收敛成已知值；未知值返回空串（即清空复核状态）。"""
    text = (value or "").strip().lower()
    return text if text in REVIEW_KINDS else ""


def sanitize_id(value: str) -> str:
    """把任意 ID 变成文件名安全的形式；规则与 memstore.sanitizeID 相同。"""
    text = (value or "").strip().lower()
    kept: list[str] = []
    for character in text:
        if "a" <= character <= "z" or "0" <= character <= "9":
            kept.append(character)
        elif character in "-_.":
            kept.append(character)
        elif character == " ":
            kept.append("-")
    result = "".join(kept).strip(".-_")
    return result[:80]


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


@dataclass
class Relation:
    """一条档案到档案的有向关系；``kind`` 是「朋友」这类自由标签。"""

    to: str = ""
    kind: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, str]:
        data = {"to": self.to, "kind": self.kind}
        if self.note:
            data["note"] = self.note
        return data

    @classmethod
    def from_dict(cls, value: Any) -> "Relation | None":
        if not isinstance(value, dict):
            return None
        to = _text(value.get("to")).strip()
        kind = _text(value.get("kind")).strip()
        if not to or not kind:
            return None
        return cls(to=to, kind=kind, note=_text(value.get("note")).strip())


@dataclass
class Entry:
    """一个记忆文件（entity 档案或 point 记忆点）。"""

    id: str = ""
    kind: str = ""
    type: str = ""
    name: str = ""
    aliases: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    summary: str = ""
    content: str = ""
    tags: list[str] = field(default_factory=list)
    participants: list[str] = field(default_factory=list)
    entity_ids: list[str] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    merged_into: str = ""
    review: str = ""
    review_note: str = ""
    review_patch: str = ""
    checked_at: datetime | None = None
    stale_after: datetime | None = None
    failed_checks: int = 0
    pinned: bool = False
    confidence: float = 0.0
    source: str = ""
    author: str = ""
    scope: str = ""
    evidence: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
    archived: bool = False

    # 运行时字段：由 store 填入，不写进 frontmatter。
    path: str = field(default="", compare=False, repr=False)

    def headline(self, limit: int = 120) -> str:
        """工具结果里的一行摘要：优先 summary，其次正文首段。"""
        text = self.summary.strip() or self.content.strip()
        text = " ".join(text.split())
        if len(text) > limit:
            return text[: limit - 1] + "…"
        return text

    def effective_updated_at(self) -> datetime | None:
        return self.updated_at or self.created_at

    def is_active(self) -> bool:
        return not self.archived and not self.merged_into

    def clean_relations(self) -> None:
        cleaned: list[Relation] = []
        seen: set[tuple[str, str, str]] = set()
        for relation in self.relations:
            if not isinstance(relation, Relation):
                relation = Relation.from_dict(relation)  # type: ignore[arg-type]
            if relation is None or not relation.to or not relation.kind:
                continue
            key = (relation.to, relation.kind, relation.note)
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(relation)
        self.relations = cleaned


@dataclass
class WriteInput:
    """一次写入的输入。

    空 summary/content 在覆盖实体时会沿用旧值；aliases/tags/keys 取并集；
    merged_into / review / pinned / archived 等维护字段由存储层保留。
    """

    id: str = ""
    kind: str = ""
    type: str = ""
    name: str = ""
    aliases: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    summary: str = ""
    content: str = ""
    tags: list[str] = field(default_factory=list)
    participants: list[str] = field(default_factory=list)
    entity_ids: list[str] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    review: str = ""
    review_note: str = ""
    confidence: float = 0.0
    source: str = ""
    evidence: int = 0
    author: str = ""
    pinned: bool = False


# 复核状态机里允许的 review 值。
REVIEW_STATES = REVIEW_KINDS


def limit_runes(value: str, limit: int) -> str:
    """按 Unicode 字符数截断；与 Go ``limitRunes`` 一致。"""
    if value is None:
        return ""
    if len(value) <= limit:
        return value
    return value[:limit]


def clean_list(values: Any, max_items: int, max_runes: int) -> list[str]:
    """去空白、去重、截断并限制条数。"""
    result: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        if not isinstance(value, str):
            continue
        value = limit_runes(value.strip(), max_runes)
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
        if len(result) >= max_items:
            break
    return result


def clean_relations(values: Any, max_items: int = MAX_ALIASES) -> list[Relation]:
    """规范化关系边；自环与缺少端点/类型的边丢弃。"""
    result: list[Relation] = []
    for value in values or []:
        relation = value if isinstance(value, Relation) else Relation.from_dict(value)
        if relation is None:
            continue
        to = sanitize_id(relation.to)
        kind = limit_runes(relation.kind.strip(), 40)
        if not to or not kind:
            continue
        result.append(
            Relation(
                to=to,
                kind=kind,
                note=limit_runes(relation.note.strip(), 200),
            )
        )
        if len(result) >= max_items:
            break
    return result


def merge_relations(existing: Any, extra: Any) -> list[Relation]:
    """保留旧边并追加新边，按目标 + 类型去重。"""
    result = clean_relations(existing)
    for relation in clean_relations(extra):
        found = False
        for index, current in enumerate(result):
            if current.to == relation.to and current.kind == relation.kind:
                if not current.note and relation.note:
                    result[index].note = relation.note
                found = True
                break
        if not found:
            result.append(relation)
    return result


def clamp_confidence(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, number))


def slug(value: str) -> str:
    """由名称派生稳定文件名；非 ASCII 被丢弃时追加短哈希，避免中文名共用文件。"""
    value = (value or "").strip()
    lost = False
    for character in value.lower():
        if (
            "a" <= character <= "z"
            or "0" <= character <= "9"
            or character in "-_. "
        ):
            continue
        lost = True
    cleaned = sanitize_id(value)
    if not lost:
        return cleaned
    suffix = hashlib.sha256(value.lower().encode("utf-8")).hexdigest()[:8]
    if not cleaned:
        return "m-" + suffix
    if len(cleaned) > 70:
        cleaned = cleaned[:70].rstrip(".-_")
    return cleaned + "-" + suffix
