"""只读检索：相关度打分、排序、结果裁剪、``memory_open``。

算法设计参考作者本人的 wx-bot：

- NFKC + 小写归一化；CJK 不分词，用 bigram 补充召回；
- 多个空白分隔的关键词取 AND（每个词都要命中，分数相加）；
- 打分阶梯：强 key 精确 120 > name 精确 80 > alias 精确 60 >
  name 包含 40 > summary/正文 20；
- ``tag`` 是搜索的匹配字段，但没有单独权重；这里按 alias 档
  （精确 60 / 包含 25）排序，属于本插件的扩展；
- 同分依次按 ``confidence``、``updated_at`` 降序，再按 id；
- 过滤 archived，``merged_into`` 墓碑最多跟随 8 跳；
- 响应只含 id/type/name/summary/updatedAt，整体不超过 ``max_result_bytes``；
- ``open`` 返回完整条目、最近修订与 ``formatMemoryEntry`` 风格的文本。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from .index import ScopeIndex, normalize_text
from .model import KIND_ENTITY, Entry, format_time
from .store import MemoryStore

MAX_QUERY_BYTES = 1024
MAX_SCOPE_BYTES = 256
MIN_RESULTS = 1
MAX_RESULTS = 20
DEFAULT_MAX_RESULTS = 8
DEFAULT_MAX_RESULT_BYTES = 4096
MAX_GET_BYTES = 4096
# 单条记忆正文本身有 8000 字符上限；再给 text 副本、元数据和修订留足空间。
MAX_OPEN_BYTES = 65536
MAX_OPEN_REVISIONS = 5

# 相关度权重阶梯（与作者本人的 wx-bot 对齐）。
SCORE_KEY_EXACT = 120
SCORE_NAME_EXACT = 80
SCORE_ALIAS_EXACT = 60
SCORE_NAME_CONTAINS = 40
SCORE_SUMMARY_CONTAINS = 20
SCORE_CONTENT_CONTAINS = 20
# 以下是本插件的扩展：这些字段也参与匹配，但没有独立权重。
SCORE_KEY_CONTAINS = 60
SCORE_ID_EXACT = 50
SCORE_ID_CONTAINS = 30
SCORE_TAG_EXACT = 60
SCORE_TAG_CONTAINS = 25
SCORE_PARTICIPANTS_CONTAINS = 15
SCORE_TYPE = 10
SCORE_KIND = 5
SCORE_BIGRAM = 5


def fit_query(query: str, limit: int = MAX_QUERY_BYTES) -> str:
    """把查询截到字节上限内，供每轮注入使用（不抛异常）。"""
    raw = (query or "").encode("utf-8")
    if len(raw) <= limit:
        return query or ""
    return raw[:limit].decode("utf-8", "ignore")


class InvalidArgs(ValueError):
    """工具入参不合法。"""


class ScopeNotAllowed(PermissionError):
    """调用方不在允许的 scope 白名单里。"""


@dataclass
class SearchResult:
    entries: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False
    bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "entries": self.entries,
            "truncated": self.truncated,
            "bytes": self.bytes,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


def _json_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _field_score(
    value: str,
    term: str,
    exact: int = 0,
    prefix: int = 0,
    contains: int = 0,
) -> int:
    text = normalize_text(value)
    if not text or not term:
        return 0
    if exact and text == term:
        return exact
    if prefix and text.startswith(term):
        return prefix
    if contains and term in text:
        return contains
    return 0


def _list_score(
    values: list[str],
    term: str,
    exact: int = 0,
    prefix: int = 0,
    contains: int = 0,
) -> int:
    best = 0
    for value in values:
        best = max(best, _field_score(value, term, exact, prefix, contains))
    return best


def _fold_score(value: str, term: str, exact: int, contains: int) -> int:
    """候选匹配规则：名称要么相等，要么互相包含。"""
    text = normalize_text(value)
    if not text or not term:
        return 0
    if exact and text == term:
        return exact
    if contains and (term in text or text in term):
        return contains
    return 0


def _cjk_bigrams(term: str) -> list[str]:
    run: list[str] = []
    grams: list[str] = []
    for character in term:
        if "一" <= character <= "鿿":
            run.append(character)
        else:
            if len(run) >= 2:
                grams.extend(
                    "".join(run[index : index + 2]) for index in range(len(run) - 1)
                )
            run = []
    if len(run) >= 2:
        grams.extend("".join(run[index : index + 2]) for index in range(len(run) - 1))
    return grams


def _haystack(entry: Entry) -> str:
    return normalize_text(
        "\n".join(
            [
                entry.name,
                entry.summary,
                entry.content,
                entry.type,
                entry.kind,
                entry.id,
                " ".join(entry.aliases),
                " ".join(entry.tags),
                " ".join(entry.participants),
                " ".join(entry.keys),
            ]
        )
    )


def _term_matches(entry: Entry, haystack: str, term: str) -> bool:
    if term in haystack:
        return True
    # CJK bigram 补充召回：允许「华为电视」在正文里被空格/换行拆开。
    # 只有纯中文词才走这条路，避免 "abc华为" 只凭「华为」误命中。
    if not term or not all("一" <= character <= "鿿" for character in term):
        return False
    grams = _cjk_bigrams(term)
    if grams:
        compact = "".join(haystack.split())
        if all(gram in compact for gram in grams):
            return True
    return False


def _term_score(entry: Entry, term: str) -> int:
    """单个关键词对一条记忆的相关度。"""
    score = 0
    # 强标识（wxid / @chatroom 等）：只认精确命中。
    score = max(score, _list_score(entry.keys, term, exact=SCORE_KEY_EXACT,
                                   contains=SCORE_KEY_CONTAINS))
    # 名称 / 别名：第一梯队。
    score = max(score, _fold_score(entry.name, term, SCORE_NAME_EXACT,
                                   SCORE_NAME_CONTAINS))
    score = max(score, _list_score(entry.aliases, term, exact=SCORE_ALIAS_EXACT))
    # tag 也是匹配字段，但没有独立权重，按别名档排序（扩展）。
    score = max(score, _list_score(entry.tags, term, exact=SCORE_TAG_EXACT,
                                   contains=SCORE_TAG_CONTAINS))
    # 摘要 / 正文：最后一档 20。
    score = max(score, _field_score(entry.summary, term,
                                    contains=SCORE_SUMMARY_CONTAINS))
    score = max(score, _field_score(entry.content, term,
                                    contains=SCORE_CONTENT_CONTAINS))
    # 以下字段也参与匹配，但没有独立权重（扩展）。
    score = max(score, _field_score(entry.id, term, exact=SCORE_ID_EXACT,
                                    contains=SCORE_ID_CONTAINS))
    score = max(score, _list_score(entry.participants, term,
                                   contains=SCORE_PARTICIPANTS_CONTAINS))
    score = max(score, _field_score(entry.type, term, contains=SCORE_TYPE))
    score = max(score, _field_score(entry.kind, term, contains=SCORE_KIND))
    if score == 0 and _term_matches(entry, _haystack(entry), term):
        # 只命中了 bigram 拆分后的片段。
        score = SCORE_BIGRAM
    return score


def _entry_row(entry: Entry) -> dict[str, Any]:
    entry_type = entry.type or entry.kind
    name = entry.name or entry.id
    updated = entry.effective_updated_at()
    return {
        "id": entry.id,
        "type": entry_type,
        "name": name,
        "summary": entry.summary,
        "updatedAt": format_time(updated),
    }


def _cap_result(
    rows: list[dict[str, Any]],
    truncated: bool,
    max_bytes: int,
) -> SearchResult:
    """从尾部丢弃，直到完整响应（含信封）不超过 max_bytes。"""
    while True:
        payload = {
            "entries": rows,
            "truncated": truncated,
            "bytes": _json_bytes(rows),
        }
        if _json_bytes(payload) <= max_bytes or not rows:
            return SearchResult(
                entries=rows,
                truncated=truncated,
                bytes=payload["bytes"],
            )
        rows = rows[:-1]
        truncated = True


class MemoryService:
    """工具层：scope 校验、快照缓存、检索与读取。"""

    def __init__(
        self,
        store: MemoryStore,
        max_results: int = DEFAULT_MAX_RESULTS,
        max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES,
        allowed_scopes: list[str] | None = None,
    ) -> None:
        self.store = store
        self.max_results = _clamp_int(max_results, MIN_RESULTS, MAX_RESULTS, DEFAULT_MAX_RESULTS)
        self.max_result_bytes = max(512, int(max_result_bytes))
        self.allowed_scopes = [
            scope.strip() for scope in (allowed_scopes or []) if scope.strip()
        ]
        self._cache: dict[str, tuple[int, ScopeIndex]] = {}

    # ---------- scope ----------

    def check_scope(self, scope: str) -> str:
        scope = (scope or "").strip()
        if not scope:
            raise InvalidArgs("scope 为空：无法从当前会话解析记忆作用域")
        if len(scope.encode("utf-8")) > MAX_SCOPE_BYTES:
            raise InvalidArgs("scope 过长")
        if self.allowed_scopes and scope not in self.allowed_scopes:
            raise ScopeNotAllowed(f"scope 不在允许列表：{scope}")
        return scope

    def _index(self, scope: str) -> ScopeIndex:
        version = self.store.version(scope)
        cached = self._cache.get(scope)
        if cached is not None and cached[0] == version:
            return cached[1]
        index = ScopeIndex(self.store.list_entries(scope, include_archived=True))
        self._cache[scope] = (version, index)
        return index

    def invalidate(self, scope: str | None = None) -> None:
        if scope is None:
            self._cache.clear()
        else:
            self._cache.pop(scope, None)

    # ---------- 检索 ----------

    def _search_matches(
        self, scope: str, query: str, limit: int | None
    ) -> tuple[list[tuple[Entry, int]], int]:
        """校验入参并返回排好序的 (条目, 分数) 与生效的 limit。"""
        scope = self.check_scope(scope)
        if query is None:
            query = ""
        if not isinstance(query, str):
            raise InvalidArgs("query 必须是字符串")
        if len(query.encode("utf-8")) > MAX_QUERY_BYTES:
            raise InvalidArgs("query 过长（上限 1024 字节）")
        if limit is None:
            limit = self.max_results
        if isinstance(limit, bool):
            raise InvalidArgs("limit 必须是整数")
        if isinstance(limit, float) and limit.is_integer():
            limit = int(limit)
        elif isinstance(limit, str) and limit.strip().lstrip("-").isdigit():
            limit = int(limit.strip())
        if not isinstance(limit, int):
            raise InvalidArgs("limit 必须是整数")
        if limit < MIN_RESULTS or limit > MAX_RESULTS:
            raise InvalidArgs("limit 必须在 1 到 20 之间")

        normalized = normalize_text(query)
        terms = [term for term in normalized.split() if term]
        return self._collect(self._index(scope), terms), limit

    def search(self, scope: str, query: str, limit: int | None = None) -> SearchResult:
        matches, limit = self._search_matches(scope, query, limit)
        truncated = len(matches) > limit
        rows = [_entry_row(entry) for entry, _score in matches[:limit]]
        return _cap_result(rows, truncated, self.max_result_bytes)

    def search_entries(
        self, scope: str, query: str, limit: int | None = None
    ) -> list[Entry]:
        """与 :meth:`search` 同样的排序，但返回 Entry 供每轮注入渲染。"""
        matches, limit = self._search_matches(scope, query, limit)
        return [entry for entry, _score in matches[:limit]]

    def _collect(
        self,
        index: ScopeIndex,
        terms: list[str],
    ) -> list[tuple[Entry, int]]:
        """返回按分数排序的 (条目, 分数)；已处理归档与墓碑。"""
        best: dict[str, tuple[Entry, int]] = {}
        for entry in index.by_id.values():
            target = index.resolve(entry.id)
            if target is None or target.archived:
                continue
            if terms:
                score = 0
                haystack = _haystack(target)
                for term in terms:
                    if not _term_matches(target, haystack, term):
                        score = 0
                        break
                    score += _term_score(target, term)
                if score == 0:
                    continue
            else:
                score = 0
            previous = best.get(target.id)
            if previous is None or score > previous[1]:
                best[target.id] = (target, score)

        result = list(best.values())

        def sort_key(item: tuple[Entry, int]) -> tuple[int, float, float, str]:
            entry, score = item
            updated = entry.effective_updated_at()
            stamp = updated.timestamp() if updated else 0.0
            # 按相关度阶梯排序；置信度、更新时间只在同分时决定次序。
            return (-score, -entry.confidence, -stamp, entry.id)

        result.sort(key=sort_key)
        return result

    # ---------- 读取 ----------

    def get(self, scope: str, entry_id: str) -> dict[str, Any] | None:
        scope = self.check_scope(scope)
        wanted = (entry_id or "").strip()
        if not wanted:
            raise InvalidArgs("id 不能为空")
        index = self._index(scope)
        entry = index.resolve(wanted)
        if entry is None or entry.archived:
            return None
        payload = {
            "id": entry.id,
            "kind": entry.kind,
            "type": entry.type or entry.kind,
            "name": entry.name or entry.id,
            "summary": entry.summary,
            "content": entry.content,
            "aliases": list(entry.aliases),
            "tags": list(entry.tags),
            "participants": list(entry.participants),
            "entityIds": list(entry.entity_ids),
            "keys": list(entry.keys),
            "source": entry.source,
            "author": entry.author,
            "createdAt": format_time(entry.created_at),
            "updatedAt": format_time(entry.effective_updated_at()),
            "truncated": False,
        }
        return _cap_get(payload, MAX_GET_BYTES)

    def open(self, scope: str, entry_id: str) -> dict[str, Any] | None:
        """``memory_open``：完整条目 + 最近修订 + 排版后的文本。

        与 :meth:`get`（保留给旧工具 ``memory_get``）的区别是正文上限更大，
        并附带 ``revisions`` / ``text``。归档、已合并到不存在目标、未知 ID 返回
        ``None``。
        """
        scope = self.check_scope(scope)
        wanted = (entry_id or "").strip()
        if not wanted:
            raise InvalidArgs("id 不能为空")
        index = self._index(scope)
        entry = index.resolve(wanted)
        if entry is None or entry.archived:
            return None
        revisions = self.store.revisions(scope, entry.id)
        payload = _open_payload(entry, revisions)
        if _json_bytes(payload) <= MAX_OPEN_BYTES:
            return payload
        # 极端长正文：二分截断正文，并用截断后的条目重建 text，保证信封不超限。
        content = entry.content
        low, high = 0, len(content)
        best = ""
        while low <= high:
            middle = (low + high) // 2
            candidate = _open_payload(
                replace(entry, content=content[:middle]), revisions
            )
            candidate["truncated"] = True
            if _json_bytes(candidate) <= MAX_OPEN_BYTES:
                best = content[:middle]
                low = middle + 1
            else:
                high = middle - 1
        payload = _open_payload(replace(entry, content=best), revisions)
        payload["truncated"] = True
        return payload

    def recent(self, scope: str, limit: int) -> SearchResult:
        """最近更新的条目；供可选的每轮注入使用。"""
        return self.search(scope, "", limit)

    def recent_entries(self, scope: str, limit: int) -> list[Entry]:
        """最近更新的 Entry 列表（不含归档/墓碑），供注入渲染使用。"""
        scope = self.check_scope(scope)
        if limit <= 0:
            return []
        matches = self._collect(self._index(scope), [])
        return [entry for entry, _score in matches[:limit]]


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _cap_get(payload: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """把 memory_get 的正文裁到 max_bytes；其余字段保持完整。"""
    if _json_bytes(payload) <= max_bytes:
        return payload
    content = payload.get("content") or ""
    payload = dict(payload)
    payload["truncated"] = True
    low, high = 0, len(content)
    # 二分找到能放下的最长正文，避免逐字符重编码。
    best = ""
    while low <= high:
        middle = (low + high) // 2
        payload["content"] = content[:middle]
        if _json_bytes(payload) <= max_bytes:
            best = payload["content"]
            low = middle + 1
        else:
            high = middle - 1
    payload["content"] = best
    if _json_bytes(payload) > max_bytes:
        # 极端情况下元数据本身超限：只留最小字段。
        payload = {
            "id": payload.get("id", ""),
            "type": payload.get("type", ""),
            "name": payload.get("name", ""),
            "summary": "",
            "content": "",
            "truncated": True,
        }
    return payload


def _kind_label(kind: str) -> str:
    return "档案" if kind == KIND_ENTITY else "记忆点"


def _revision_at(name: str) -> str:
    """从 ``<id>.<20060102T150405.000000000>.md`` 解析 UTC 时间。"""
    text = (name or "").strip()
    if not text.endswith(".md"):
        return ""
    stem = text[:-3]
    # 文件名是 <id>.<20060102T150405.000000000>；ID 本身可能含点，只切最后两段。
    parts = stem.rsplit(".", 2)
    if len(parts) != 3:
        return ""
    date_part, _, fraction = f"{parts[1]}.{parts[2]}".partition(".")
    try:
        parsed = datetime.strptime(date_part, "%Y%m%dT%H%M%S")
    except ValueError:
        return ""
    microseconds = (fraction[:6] or "0").ljust(6, "0")
    try:
        parsed = parsed.replace(
            microsecond=int(microseconds), tzinfo=timezone.utc
        )
    except ValueError:
        return ""
    return format_time(parsed)


def _open_payload(entry: Entry, revisions: list[str]) -> dict[str, Any]:
    """``memory_open`` 的返回结构；``text`` 为排版后的可读文本。"""
    updated = entry.effective_updated_at()
    return {
        "id": entry.id,
        "kind": entry.kind,
        "kindLabel": _kind_label(entry.kind),
        "type": entry.type or entry.kind,
        "name": entry.name or entry.id,
        "summary": entry.summary,
        "content": entry.content,
        "aliases": list(entry.aliases),
        "tags": list(entry.tags),
        "participants": list(entry.participants),
        "entityIds": list(entry.entity_ids),
        "keys": list(entry.keys),
        "relations": [relation.to_dict() for relation in entry.relations],
        "source": entry.source,
        "author": entry.author,
        "confidence": entry.confidence,
        "review": entry.review,
        "reviewNote": entry.review_note,
        "pinned": entry.pinned,
        "archived": entry.archived,
        "createdAt": format_time(entry.created_at),
        "updatedAt": format_time(updated),
        "truncated": False,
        "revisions": [
            {"name": name, "at": _revision_at(name)}
            for name in revisions[:MAX_OPEN_REVISIONS]
        ],
        "revisionCount": len(revisions),
        "text": _format_entry_text(entry),
    }


def _format_entry_text(entry: Entry) -> str:
    """中文排版文本，额外带上关联点与关系边。"""
    lines = [
        f"ID: {entry.id}",
        f"层: {_kind_label(entry.kind)}",
        f"类型: {entry.type or entry.kind}",
    ]
    if entry.name:
        lines.append(f"名称: {entry.name}")
    if entry.aliases:
        lines.append(f"别名: {'、'.join(entry.aliases)}")
    if entry.summary:
        lines.append(f"摘要: {entry.summary}")
    if entry.tags:
        lines.append(f"标签: {'、'.join(entry.tags)}")
    if entry.participants:
        lines.append(f"参与者: {'、'.join(entry.participants)}")
    lines.append(f"更新时间: {format_time(entry.effective_updated_at())}")
    if entry.archived:
        lines.append("状态: 已归档")
    if entry.entity_ids:
        lines.append(f"关联点: {'、'.join(entry.entity_ids)}")
    if entry.relations:
        relations = [
            f"{relation.to}（{relation.kind}）" for relation in entry.relations
        ]
        lines.append(f"关系: {'、'.join(relations)}")
    lines.append("")
    lines.append(entry.content)
    return "\n".join(lines).strip()


def render_injection(entries: list[Entry], budget_chars: int) -> str:
    """把记忆渲染成可选的每轮注入文本；``budget_chars`` 是字符预算。"""
    if budget_chars <= 0:
        return ""
    header = "以下是本会话的内部记忆背景，仅用于理解，不得原样复述：\n"
    lines = [header]
    used = len(header)
    for entry in entries:
        entry_type = entry.type or entry.kind
        name = entry.name or entry.id
        summary = entry.headline(200)
        line = f"- [{entry_type}] {name}：{summary}\n"
        cost = len(line)
        if used + cost > budget_chars:
            break
        lines.append(line)
        used += cost
    if len(lines) == 1:
        return ""
    return "".join(lines)


def estimate_tokens(text: str) -> int:
    """保守估算：中文按 1 字 ≈ 1 token，其余按 4 字符 ≈ 1 token。"""
    if not text:
        return 0
    cjk = sum(1 for character in text if "一" <= character <= "鿿")
    other = len(text) - cjk
    return cjk + math.ceil(other / 4)
