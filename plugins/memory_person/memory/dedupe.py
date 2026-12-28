"""跨日去重评分与自动合并。

评分权重移植自作者本人的 wx-bot：

- 同类型 +0.10
- 共享强 key +0.80；person 的两组不同 wxid 直接判 0
- 名称相同 +0.50；名称互相包含 +0.25
- 别名交集 +0.15
- 创建日期相同 +0.10

只有评分 >= ``AUTO_MERGE_SCORE``（0.9）且带共享强 key 的对才会自动合并；
``REVIEW_SCORE``（0.6）以上的其余对留给管理页人工确认。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .backup import backup_scope, prune_backups
from .index import normalize_key, normalize_name
from .model import KIND_ENTITY, UTC, Entry
from .store import MemoryStore

AUTO_MERGE_SCORE = 0.9
REVIEW_SCORE = 0.6


@dataclass
class DedupePair:
    a: str
    b: str
    score: float
    auto: bool
    reasons: list[str] = field(default_factory=list)


def _same_day(a: Entry, b: Entry) -> bool:
    left = a.created_at or a.updated_at
    right = b.created_at or b.updated_at
    if left is None or right is None:
        return False
    return left.astimezone(UTC).strftime("%Y%m%d") == right.astimezone(UTC).strftime("%Y%m%d")


def _shared_key(a: Entry, b: Entry) -> bool:
    for left in a.keys:
        for right in b.keys:
            if normalize_key(left) == normalize_key(right):
                return True
    return False


def _conflicting_keys(a: Entry, b: Entry) -> bool:
    if normalize_key(a.type) != "person" or normalize_key(b.type) != "person":
        return False

    def wxids(values: list[str]) -> list[str]:
        return [
            normalize_key(value)
            for value in values
            if normalize_key(value).startswith("wxid_")
        ]

    left, right = wxids(a.keys), wxids(b.keys)
    if not left or not right:
        return False
    return not any(value in right for value in left)


def _alias_overlap(a: Entry, b: Entry) -> bool:
    left = {normalize_name(alias) for alias in a.aliases if normalize_name(alias)}
    right = {normalize_name(alias) for alias in b.aliases if normalize_name(alias)}
    return bool(left & right)


def score_pair(a: Entry, b: Entry) -> tuple[float, list[str]]:
    """返回 0..1 的评分与依据；逐项对照 Go ``ScorePair``。"""
    if normalize_key(a.type) != normalize_key(b.type):
        return 0.0, []
    score = 0.10
    reasons = ["同类型"]
    if _shared_key(a, b):
        score += 0.80
        reasons.append("相同强标识")
    elif _conflicting_keys(a, b):
        return 0.0, []

    name_a, name_b = normalize_name(a.name), normalize_name(b.name)
    if name_a and name_a == name_b:
        score += 0.50
        reasons.append("名称相同")
    elif name_a and name_b and (name_a in name_b or name_b in name_a):
        score += 0.25
        reasons.append("名称互相包含")

    if _alias_overlap(a, b):
        score += 0.15
        reasons.append("别名有交集")
    if _same_day(a, b):
        score += 0.10
        reasons.append("证据时间重叠")
    return min(score, 1.0), reasons


def dedupe_pairs(entries: list[Entry]) -> list[DedupePair]:
    """按类型 + 名称/别名/key 分块，只比较共享线索的活跃实体。"""
    active = [
        entry
        for entry in entries
        if entry.kind == KIND_ENTITY and not entry.merged_into and not entry.archived
    ]
    blocks: dict[str, list[int]] = {}

    def block(key: str, index: int) -> None:
        if not key:
            return
        bucket = blocks.setdefault(key, [])
        if index not in bucket:
            bucket.append(index)

    for index, entry in enumerate(active):
        entry_type = normalize_key(entry.type)
        name = normalize_name(entry.name)
        if name:
            block(entry_type + "|n:" + name, index)
        for key in entry.keys:
            block(entry_type + "|k:" + normalize_key(key), index)
        for alias in entry.aliases:
            alias_name = normalize_name(alias)
            if alias_name:
                block(entry_type + "|n:" + alias_name, index)

    seen: set[tuple[int, int]] = set()
    result: list[DedupePair] = []
    for indexes in blocks.values():
        for left_index in range(len(indexes)):
            for right_index in range(left_index + 1, len(indexes)):
                left, right = indexes[left_index], indexes[right_index]
                if left > right:
                    left, right = right, left
                pair = (left, right)
                if pair in seen:
                    continue
                seen.add(pair)
                score, reasons = score_pair(active[left], active[right])
                if score < REVIEW_SCORE:
                    continue
                result.append(
                    DedupePair(
                        a=active[left].id,
                        b=active[right].id,
                        score=score,
                        auto=score >= AUTO_MERGE_SCORE,
                        reasons=reasons,
                    )
                )
    result.sort(key=lambda item: (-item.score, item.a, item.b))
    return result


def auto_merge_scope(
    store: MemoryStore,
    scope: str,
    *,
    auto_merge_score: float = AUTO_MERGE_SCORE,
    backup_keep: int = 10,
    now: datetime | None = None,
) -> list[dict]:
    """合并一个 scope 里评分 >= 阈值且 ``auto`` 的重复档案。

    每轮去重只在第一次真正合并前备份一次整个 scope（同一轮所有合并共享该
    备份）；保留更老的档案（同秒看 ID）。失败一对不影响其余，返回实际合并
    记录，供管理页/日志展示。
    """
    entries = store.list_entries(scope, include_archived=True)
    pairs = dedupe_pairs(entries)
    by_id = {entry.id: entry for entry in entries}
    survivor_of: dict[str, str] = {}

    def survivor(entry_id: str) -> str:
        for _ in range(8):
            nxt = survivor_of.get(entry_id)
            if not nxt or nxt == entry_id:
                return entry_id
            entry_id = nxt
        return entry_id

    merged: list[dict] = []
    backup_done = False
    for pair in pairs:
        if not pair.auto or pair.score < auto_merge_score:
            continue
        from_id = survivor(pair.b)
        into_id = survivor(pair.a)
        if from_id == into_id:
            continue
        left = by_id.get(from_id)
        right = by_id.get(into_id)
        if left is None or right is None:
            continue
        left_created = left.created_at or left.updated_at
        right_created = right.created_at or right.updated_at
        if left_created and right_created and (
            left_created < right_created
            or (left_created == right_created and left.id < right.id)
        ):
            from_id, into_id = into_id, from_id
            left, right = right, left
        current = store.open(scope, from_id)
        if current is None or current.merged_into:
            continue
        target = store.open(scope, into_id)
        if target is None:
            continue
        if target.merged_into:
            into_id = target.merged_into
            if into_id == from_id:
                continue
        reason = f"每日去重：评分 {pair.score:.2f}（{' / '.join(pair.reasons)}）"
        if not backup_done:
            try:
                backup_scope(store, scope, reason, suffix="dedupe", now=now)
            except (OSError, ValueError):
                # 备份失败时不做任何合并，避免无法撤销。
                break
            backup_done = True
        try:
            store.merge(scope, from_id, into_id, reason)
        except (OSError, RuntimeError):
            continue
        survivor_of[from_id] = into_id
        merged.append(
            {
                "from": from_id,
                "into": into_id,
                "score": pair.score,
                "reasons": pair.reasons,
                "backup_reason": reason,
            }
        )
    if merged:
        prune_backups(store.root, backup_keep)
    return merged
