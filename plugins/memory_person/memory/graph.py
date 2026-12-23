"""记忆图谱 JSON（结构与作者本人的 wx-bot 兼容）。

输出结构（``generatedAt`` + ``scopes``）由前端 ``memory-galaxy.js`` 直接消费。四层节点：

- layer 0：会话作用域中心；
- layer 1：类型索引；
- layer 2：实体档案；
- layer 3：记忆点。

边只有 ``layer`` / ``mention`` / ``loose`` / ``relation`` 四种；``mention``
严格来自记忆点的 ``entity_ids``，不做名称猜测。
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime

from .dedupe import DedupePair, dedupe_pairs
from .model import (
    KIND_ENTITY,
    KIND_POINT,
    REVIEW_AMBIGUOUS,
    REVIEW_CONFLICT,
    REVIEW_DANGLING,
    REVIEW_MERGE,
    REVIEW_STALE,
    REVIEW_THIN,
    REVIEW_UNVERIFIED,
    UTC,
    Entry,
    format_time,
)

GRAPH_TYPE_ORDER = ["person", "event", "topic", "place", "item", "note"]
GRAPH_TYPE_LABELS = {
    "person": "人物",
    "event": "事件",
    "topic": "话题",
    "place": "地点",
    "item": "物品",
    "note": "其他",
}
MAX_MERGE_HOPS = 8
DEFAULT_OVERVIEW_LIMIT = 600
MIN_OVERVIEW_LIMIT = 24
MAX_OVERVIEW_LIMIT = 5000
HOT_TAG_LIMIT = 40
COMMUNITY_LABEL_MIN_COUNT = 5


def generated_at(now: datetime | None = None) -> str:
    """``generatedAt`` 格式：UTC 的 ``YYYY-MM-DD HH:MM``。"""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return moment.strftime("%Y-%m-%d %H:%M")


def catalog_scope(scope: str, label: str) -> dict:
    """``?catalog=1`` 里的一个 scope：字段齐全，数组按 Go 零值输出 null。"""
    return {
        "id": scope,
        "label": label,
        "kind": "",
        "stats": {
            "entities": 0,
            "points": 0,
            "linked": 0,
            "loose": 0,
            "archived": 0,
            "dupPairs": 0,
            "flagged": 0,
            "review": 0,
            "days": None,
        },
        "types": None,
        "nodes": None,
        "edges": None,
        "inbox": None,
    }


def build_graph(
    scope: str,
    label: str,
    entries: list[Entry],
    now: datetime | None = None,
) -> dict:
    """把一个 scope 的全部条目转成前端图谱负载。"""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)

    by_id = {entry.id: entry for entry in entries if entry.id}
    entities = [
        entry
        for entry in entries
        if entry.kind == KIND_ENTITY and not entry.merged_into and entry.id
    ]
    points = [entry for entry in entries if entry.kind == KIND_POINT and entry.id]
    entities.sort(key=lambda entry: entry.id)
    points.sort(key=_point_sort_key)

    def parent(entry_id: str) -> Entry | None:
        """沿墓碑链找到活着的实体档案；不存在的目标返回 None。"""
        seen: set[str] = set()
        current = entry_id
        for _ in range(MAX_MERGE_HOPS):
            if not current or current in seen:
                return None
            seen.add(current)
            entry = by_id.get(current)
            if entry is None or entry.kind != KIND_ENTITY:
                return None
            if not entry.merged_into:
                return entry
            current = entry.merged_into
        return None

    links: dict[str, list[str]] = {}
    loose: list[Entry] = []
    for point in points:
        parents: list[str] = []
        for entry_id in point.entity_ids:
            target = parent(entry_id)
            if target is None:
                continue
            if target.id not in parents:
                parents.append(target.id)
        if not parents:
            loose.append(point)
            continue
        links[point.id] = parents

    active_by_id = {entry.id: entry for entry in entities}
    types = _graph_types(entities, loose)
    pairs = dedupe_pairs(entries)
    flagged: set[str] = set()
    for pair in pairs:
        flagged.add(pair.a)
        flagged.add(pair.b)

    type_of_entity: dict[str, str] = {}
    point_count: dict[str, int] = {}
    for point in points:
        for entry_id in links.get(point.id, []):
            point_count[entry_id] = point_count.get(entry_id, 0) + 1

    relation_pairs: list[tuple[str, str]] = []
    nodes: list[dict] = [
        {
            "id": f"r|{scope}",
            "scope": scope,
            "layer": 0,
            "kind": "root",
            "type": "root",
            "name": label,
            "summary": "会话作用域中心",
            "flags": [],
            "archived": False,
            "counts": {"l2": len(entities), "l3": len(points), "loose": len(loose)},
        }
    ]
    edges: list[dict] = []
    graph_types: list[dict] = []

    for typ in types:
        type_entities = [entry for entry in entities if _graph_type(entry.type) == typ]
        type_loose = sum(1 for point in loose if _graph_type(point.type) == typ)
        type_points = type_loose + sum(point_count.get(entry.id, 0) for entry in type_entities)
        graph_types.append(
            {
                "type": typ,
                "label": _graph_type_label(typ),
                "entityCount": len(type_entities),
                "pointCount": type_points,
                "loose": type_loose,
            }
        )
        nodes.append(
            {
                "id": f"t|{scope}|{typ}",
                "scope": scope,
                "layer": 1,
                "kind": "type",
                "type": typ,
                "name": _graph_type_label(typ),
                "summary": f"{len(type_entities)} 个档案 · {type_points} 条记忆点",
                "counts": {"l2": len(type_entities), "l3": type_points, "loose": type_loose},
                "flags": [],
                "archived": False,
            }
        )
        edges.append(
            {
                "id": f"l|0|{scope}|{typ}",
                "source": f"r|{scope}",
                "target": f"t|{scope}|{typ}",
                "kind": "layer",
                "layer": 1,
                "type": typ,
                "weight": 0.5,
            }
        )

    for entry in entities:
        typ = _graph_type(entry.type)
        type_of_entity[entry.id] = typ
        flags: list[str] = []
        if entry.archived:
            flags.append("archived")
        if entry.review:
            flags.append("review:" + entry.review)
        if entry.id in flagged and entry.review != REVIEW_MERGE:
            flags.append("review:merge")
        if point_count.get(entry.id, 0) == 0:
            flags.append("no-evidence")
        nodes.append(
            _compact(
                {
                    "id": f"e|{scope}|{entry.id}",
                    "scope": scope,
                    "layer": 2,
                    "kind": "entity",
                    "type": typ,
                    "name": _graph_name(entry.name, entry.id),
                    "summary": entry.summary,
                    "content": _truncate(entry.content, 900),
                    "tags": _limit_list(entry.tags, 12),
                    "aliases": _limit_list(entry.aliases, 12),
                    "keys": _limit_list(entry.keys, 12),
                    "participants": _limit_list(entry.participants, 20),
                    "counts": {"points": point_count.get(entry.id, 0)},
                    "flags": flags,
                    "archived": entry.archived,
                    "review": entry.review,
                    "reviewNote": entry.review_note,
                    "reviewPatch": entry.review_patch,
                    "checkedAt": format_time(entry.checked_at),
                    "staleAfter": format_time(entry.stale_after),
                    "pinned": entry.pinned,
                    "confidence": entry.confidence,
                    "source": entry.source,
                    "ts": format_time(entry.effective_updated_at()),
                    "day": _entry_day(entry),
                }
            )
        )
        edges.append(
            {
                "id": f"l|1|{scope}|{entry.id}",
                "source": f"t|{scope}|{typ}",
                "target": f"e|{scope}|{entry.id}",
                "kind": "layer",
                "layer": 2,
                "type": typ,
                "weight": 0.3,
            }
        )
        for relation in entry.relations:
            target = parent(relation.to)
            if target is None or target.id == entry.id:
                continue
            relation_pairs.append((entry.id, target.id))
            edges.append(
                _compact(
                    {
                        "id": f"rel|{scope}|{entry.id}|{target.id}|{relation.kind}",
                        "source": f"e|{scope}|{entry.id}",
                        "target": f"e|{scope}|{target.id}",
                        "kind": "relation",
                        "layer": 2,
                        "type": typ,
                        "label": relation.kind,
                        "note": relation.note,
                        "weight": round(2.2 + max(0.0, min(1.0, entry.confidence)) * 0.6, 3),
                    }
                )
            )

    for point in points:
        parents = links.get(point.id, [])
        node = _point_node(scope, point, loose=not parents)
        if parents:
            node["entityId"] = parents[0]
            survivor = active_by_id.get(parents[0])
            if survivor is not None:
                node["entityName"] = _graph_name(survivor.name, parents[0])
        else:
            node["entityId"] = None
            node["entityName"] = None
        nodes.append(_compact(node))
        if not parents:
            edges.append(
                {
                    "id": f"lo|{scope}|{point.id}",
                    "source": f"t|{scope}|{_graph_type(point.type)}",
                    "target": f"p|{scope}|{point.id}",
                    "kind": "loose",
                    "layer": 3,
                    "type": _graph_type(point.type),
                    "loose": True,
                    "weight": round(0.8 + max(0.0, min(1.0, point.confidence)) * 0.5, 3),
                }
            )
            continue
        point_weight = 1.0 + max(0.0, min(1.0, point.confidence))
        if point.archived:
            point_weight *= 0.5
        for entry_id in parents:
            edges.append(
                {
                    "id": f"m|{scope}|{point.id}|{entry_id}",
                    "source": f"e|{scope}|{entry_id}",
                    "target": f"p|{scope}|{point.id}",
                    "kind": "mention",
                    "layer": 3,
                    "type": _graph_type(point.type),
                    "weight": round(point_weight, 3),
                }
            )

    clusters = _annotate_graph(scope, nodes, edges, entities, relation_pairs)

    days = sorted({_entry_day(point) for point in points if _entry_day(point)})
    stats = {
        "entities": len(entities),
        "points": len(points),
        "linked": len(points) - len(loose),
        "loose": len(loose),
        "archived": sum(1 for entry in entities if entry.archived),
        "dupPairs": len(pairs),
        "flagged": len(flagged),
        "review": _count_review(entities, moment),
        "days": days,
    }
    return {
        "id": scope,
        "label": label,
        "kind": _scope_kind(scope),
        "stats": stats,
        "types": graph_types,
        "nodes": nodes,
        "edges": edges,
        "clusters": clusters,
        "inbox": _graph_inbox(scope, types, loose, pairs, active_by_id, entities, moment),
    }


def _node_score(node: dict) -> float:
    """排序用分数；缺失时按层级给一个兜底值。"""
    value = node.get("importance")
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if node.get("layer") == 0:
        return 100000.0
    if node.get("layer") == 1:
        return 1000.0
    return 0.1


def _node_archive_id(node: dict) -> str:
    parts = str(node.get("id") or "").split("|", 2)
    return parts[2] if len(parts) == 3 else ""


class _UnionFind:
    def __init__(self, values: list[str]) -> None:
        self.parent = {value: value for value in values}

    def find(self, value: str) -> str:
        root = value
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[value] != value:
            nxt = self.parent[value]
            self.parent[value] = root
            value = nxt
        return root

    def union(self, left: str, right: str) -> None:
        if left not in self.parent or right not in self.parent:
            return
        a, b = self.find(left), self.find(right)
        if a != b:
            self.parent[b] = a


def _annotate_graph(
    scope: str,
    nodes: list[dict],
    edges: list[dict],
    entities: list[Entry],
    relation_pairs: list[tuple[str, str]],
) -> list[dict]:
    """给节点补 degree/importance/community/communityLabel，并返回簇摘要。"""
    entity_by_id = {entry.id: entry for entry in entities}
    node_by_id = {node["id"]: node for node in nodes}

    degree: Counter[str] = Counter()
    relation_degree: Counter[str] = Counter()
    for edge in edges:
        source, target = edge.get("source"), edge.get("target")
        degree[source] += 1
        degree[target] += 1
        if edge.get("kind") == "relation":
            relation_degree[source] += 1
            relation_degree[target] += 1

    # 实体权重：记忆点数量、关系数量、连接度与置信度综合。
    for node in nodes:
        nid = node["id"]
        node["degree"] = int(degree.get(nid, 0))
        layer = node.get("layer")
        if layer == 0:
            node["importance"] = 100000.0
        elif layer == 1:
            counts = node.get("counts") or {}
            node["importance"] = round(
                1000.0 + float(counts.get("l2", 0)) * 0.4 + float(counts.get("l3", 0)) * 0.2,
                3,
            )
        elif layer == 2:
            entry = entity_by_id.get(_node_archive_id(node))
            points = int((node.get("counts") or {}).get("points", 0))
            confidence = max(0.0, min(1.0, float(node.get("confidence") or 0.0)))
            tags = node.get("tags") or []
            relation_count = int(relation_degree.get(nid, 0))
            raw = (
                1.5
                + points * 1.2
                + relation_count * 2.0
                + node["degree"] * 0.3
                + confidence * 1.5
                + (2.0 if node.get("pinned") else 0.0)
                + min(len(tags), 8) * 0.1
                + (0.5 if entry is not None and entry.summary else 0.0)
            )
            if node.get("archived"):
                raw *= 0.35
            node["importance"] = round(raw, 3)
        else:
            confidence = max(0.0, min(1.0, float(node.get("confidence") or 0.0)))
            raw = 0.5 + confidence + (0.15 if node.get("loose") else 0.9) + node["degree"] * 0.2
            if node.get("archived"):
                raw *= 0.5
            node["importance"] = round(raw, 3)

    # 聚类：显式关系 + 非热词共享标签并查集；小连通块按类型合桶，避免簇过碎。
    entity_ids = [entry.id for entry in entities]
    uf = _UnionFind(entity_ids)
    for left, right in relation_pairs:
        if left in uf.parent and right in uf.parent:
            uf.union(left, right)

    tag_members: dict[str, list[str]] = {}
    for entry in entities:
        seen_tags: set[str] = set()
        for tag in entry.tags:
            key = str(tag or "").strip().lower()
            if not key or key in seen_tags:
                continue
            seen_tags.add(key)
            tag_members.setdefault(key, []).append(entry.id)
    for members in tag_members.values():
        if 2 <= len(members) <= HOT_TAG_LIMIT:
            first = members[0]
            for other in members[1:]:
                uf.union(first, other)

    components: dict[str, list[str]] = {}
    for entity_id in entity_ids:
        components.setdefault(uf.find(entity_id), []).append(entity_id)

    major_groups: list[tuple[str, list[str], str]] = []
    small_by_type: dict[str, list[str]] = {}
    hot_tags = {tag for tag, members in tag_members.items() if len(members) > HOT_TAG_LIMIT}

    def pick_label(members: list[str]) -> str:
        counts: Counter[str] = Counter()
        for member in members:
            entry = entity_by_id.get(member)
            if entry is None:
                continue
            for tag in entry.tags:
                key = str(tag or "").strip()
                if key and key.lower() not in hot_tags:
                    counts[key] += 1
        if not counts:
            return ""
        label, count = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0]
        return label if count >= COMMUNITY_LABEL_MIN_COUNT else ""

    for members in components.values():
        if len(members) >= 4:
            typ_counts = Counter(
                _graph_type(entity_by_id[member].type)
                for member in members
                if member in entity_by_id
            )
            typ = sorted(typ_counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
            major_groups.append((typ, members, pick_label(members)))
        else:
            for member in members:
                entry = entity_by_id.get(member)
                if entry is not None:
                    small_by_type.setdefault(_graph_type(entry.type), []).append(member)

    groups_by_type: dict[str, list[tuple[list[str], str]]] = {}
    for typ, members, label in major_groups:
        groups_by_type.setdefault(typ, []).append((members, label))
    for typ, members in small_by_type.items():
        ordered = sorted(
            members,
            key=lambda member: (
                -_node_score(node_by_id.get(f"e|{scope}|{member}", {})),
                member,
            ),
        )
        for start in range(0, len(ordered), 12):
            chunk = ordered[start : start + 12]
            label = pick_label(chunk) if len(chunk) >= 2 else ""
            groups_by_type.setdefault(typ, []).append((chunk, label))

    community_of: dict[str, tuple[str, str]] = {}
    for typ in sorted(groups_by_type):
        groups = sorted(
            groups_by_type[typ],
            key=lambda item: (-len(item[0]), min(item[0])),
        )
        used_labels: set[str] = set()
        for index, (members, label) in enumerate(groups, start=1):
            cid = f"c|{typ}|{index}"
            base_label = label or f"{_graph_type_label(typ)}组{index}"
            display = base_label
            if display in used_labels:
                display = f"{base_label} · {index}"
            used_labels.add(display)
            for member in members:
                community_of[member] = (cid, display)

    for node in nodes:
        layer = node.get("layer")
        if layer == 0:
            node["community"] = "root"
            node["communityLabel"] = "会话"
        elif layer == 1:
            typ = _graph_type(node.get("type", ""))
            node["community"] = f"type|{typ}"
            node["communityLabel"] = _graph_type_label(typ)
        elif layer == 2:
            info = community_of.get(_node_archive_id(node))
            if info is None:
                typ = _graph_type(node.get("type", ""))
                info = (f"c|{typ}|unlinked", f"{_graph_type_label(typ)}组")
            node["community"], node["communityLabel"] = info
        else:
            parent_id = str(node.get("entityId") or "")
            info = community_of.get(parent_id)
            if info is None:
                typ = _graph_type(node.get("type", ""))
                info = (f"c|{typ}|unlinked", f"{_graph_type_label(typ)} · 未归档")
            node["community"], node["communityLabel"] = info

    cluster_map: dict[str, dict] = {}
    for node in nodes:
        if int(node.get("layer") or 0) < 2:
            continue
        cid = str(node.get("community") or "")
        if not cid:
            continue
        record = cluster_map.get(cid)
        if record is None:
            record = {
                "id": cid,
                "label": node.get("communityLabel") or cid,
                "type": _graph_type(node.get("type", "")),
                "count": 0,
                "entities": 0,
                "points": 0,
                "importance": 0.0,
            }
            cluster_map[cid] = record
        record["count"] += 1
        if node.get("layer") == 2:
            record["entities"] += 1
        else:
            record["points"] += 1
        record["importance"] = round(record["importance"] + _node_score(node), 3)
    return sorted(cluster_map.values(), key=lambda item: (-item["count"], item["id"]))


def _endpoint_id(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return str(value.get("id") or "")
    return ""


def overview_graph(graph: dict, limit: object = DEFAULT_OVERVIEW_LIMIT) -> dict:
    """把完整图谱裁剪成概览：保留 hub、按类型/社区均衡取高权重节点与相连边。"""
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = DEFAULT_OVERVIEW_LIMIT
    if wanted <= 0:
        wanted = DEFAULT_OVERVIEW_LIMIT
    limit_value = max(1, min(MAX_OVERVIEW_LIMIT, wanted))

    nodes = list(graph.get("nodes") or [])
    edges = list(graph.get("edges") or [])
    total_nodes = len(nodes)
    total_edges = len(edges)
    hubs = [node for node in nodes if int(node.get("layer") or 0) <= 1]
    rest = [node for node in nodes if int(node.get("layer") or 0) > 1]
    selected_ids = {node["id"] for node in hubs}
    budget = max(0, limit_value - len(hubs))

    if total_nodes <= limit_value:
        selected_ids.update(node["id"] for node in rest)
    elif budget > 0:
        entities = [node for node in rest if node.get("layer") == 2]
        points = [node for node in rest if node.get("layer") == 3]
        if entities:
            entity_quota = min(len(entities), max(1, int(round(budget * 0.55))))
        else:
            entity_quota = 0
        picked_entities = _pick_balanced(
            entities,
            entity_quota,
            lambda node: (node.get("type") or "note", node.get("community") or ""),
            _node_score,
        )
        selected_archives = {_node_archive_id(node) for node in picked_entities}

        def point_score(node: dict) -> float:
            score = _node_score(node)
            parent = str(node.get("entityId") or "")
            if parent and parent in selected_archives:
                score += 2.0
            return score

        remaining_quota = max(0, budget - len(picked_entities))
        picked_points = _pick_balanced(
            points,
            remaining_quota,
            lambda node: (node.get("type") or "note", node.get("community") or ""),
            point_score,
        )
        remaining_quota = max(0, remaining_quota - len(picked_points))
        picked_ids = {node["id"] for node in picked_entities} | {node["id"] for node in picked_points}
        if remaining_quota > 0:
            leftover_entities = [node for node in entities if node["id"] not in picked_ids]
            extra_entities = _pick_balanced(
                leftover_entities,
                remaining_quota,
                lambda node: (node.get("type") or "note", node.get("community") or ""),
                _node_score,
            )
            picked_entities.extend(extra_entities)
            remaining_quota -= len(extra_entities)
            picked_ids = {node["id"] for node in picked_entities} | {node["id"] for node in picked_points}
        if remaining_quota > 0:
            leftover_points = [node for node in points if node["id"] not in picked_ids]
            extra_points = _pick_balanced(
                leftover_points,
                remaining_quota,
                lambda node: (node.get("type") or "note", node.get("community") or ""),
                point_score,
            )
            picked_points.extend(extra_points)
        selected_ids.update(node["id"] for node in picked_entities)
        selected_ids.update(node["id"] for node in picked_points)

    result_nodes = [node for node in nodes if node["id"] in selected_ids]
    kept_edges = [
        edge
        for edge in edges
        if _endpoint_id(edge.get("source")) in selected_ids
        and _endpoint_id(edge.get("target")) in selected_ids
    ]

    hidden_nodes = [node for node in rest if node["id"] not in selected_ids]
    collapsed_by_type: Counter[str] = Counter()
    collapsed_by_community: Counter[str] = Counter()
    for node in hidden_nodes:
        collapsed_by_type[_graph_type(node.get("type", ""))] += 1
        cid = str(node.get("community") or "")
        if cid:
            collapsed_by_community[cid] += 1

    clusters: list[dict] = []
    for cluster in graph.get("clusters") or []:
        item = dict(cluster)
        hidden = int(collapsed_by_community.get(cluster.get("id"), 0))
        item["hidden"] = hidden
        item["visible"] = max(0, int(cluster.get("count", 0)) - hidden)
        clusters.append(item)

    overview = {
        "active": True,
        "limit": limit_value,
        "totalNodes": total_nodes,
        "visibleNodes": len(result_nodes),
        "collapsedNodes": total_nodes - len(result_nodes),
        "totalEdges": total_edges,
        "visibleEdges": len(kept_edges),
        "collapsedByType": dict(sorted(collapsed_by_type.items())),
        "collapsedByCommunity": dict(sorted(collapsed_by_community.items())),
        "clusters": clusters,
    }
    return {**graph, "nodes": result_nodes, "edges": kept_edges, "overview": overview}


def _pick_balanced(
    candidates: list[dict],
    quota: int,
    group_key,
    score,
) -> list[dict]:
    """按分组轮流取最高分节点，兼顾类型/社区多样性。"""
    if quota <= 0 or not candidates:
        return []
    groups: dict[tuple, list[dict]] = {}
    for item in candidates:
        groups.setdefault(group_key(item), []).append(item)
    for items in groups.values():
        items.sort(key=lambda node: (-score(node), str(node.get("id") or "")))
    ordered_keys = sorted(
        groups,
        key=lambda key: (-score(groups[key][0]), str(key)),
    )
    index = {key: 0 for key in ordered_keys}
    picked: list[dict] = []
    while len(picked) < quota:
        progressed = False
        for key in ordered_keys:
            if len(picked) >= quota:
                break
            position = index[key]
            if position < len(groups[key]):
                picked.append(groups[key][position])
                index[key] = position + 1
                progressed = True
        if not progressed:
            break
    return picked


def _point_sort_key(entry: Entry) -> tuple[float, str]:
    created = entry.created_at
    stamp = created.astimezone(UTC).timestamp() if created else float("-inf")
    return (stamp, entry.id)


def _point_node(scope: str, point: Entry, loose: bool) -> dict:
    flags: list[str] = []
    if loose:
        flags.append("unlinked")
    if point.archived:
        flags.append("archived")
    if point.review:
        flags.append("review:" + point.review)
    return {
        "id": f"p|{scope}|{point.id}",
        "scope": scope,
        "layer": 3,
        "kind": "point",
        "type": _graph_type(point.type),
        "name": _graph_name(point.summary, _graph_name(point.name, point.id)),
        "summary": point.summary,
        "content": _truncate(point.content, 1200),
        "tags": _limit_list(point.tags, 12),
        "participants": _limit_list(point.participants, 20),
        "flags": flags,
        "archived": point.archived,
        "review": point.review,
        "reviewNote": point.review_note,
        "confidence": point.confidence,
        "source": point.source,
        "loose": loose,
        "ts": format_time(point.effective_updated_at()),
        "day": _entry_day(point),
    }


def _graph_inbox(
    scope: str,
    types: list[str],
    loose: list[Entry],
    pairs: list[DedupePair],
    by_id: dict[str, Entry],
    entities: list[Entry],
    now: datetime,
) -> list[dict]:
    inbox: list[dict] = []
    for typ in types:
        group = [point for point in loose if _graph_type(point.type) == typ]
        if not group:
            continue
        sample: list[str] = []
        for point in group:
            if len(sample) == 3:
                break
            text = _graph_name(point.summary, point.name)
            if text:
                sample.append(text)
        inbox.append(
            {
                "id": f"inbox-loose|{scope}|{typ}",
                "kind": "unlinked",
                "type": typ,
                "title": f"{len(group)} 条未归档的{_graph_type_label(typ)}记忆点",
                "note": "这些记忆点没有 entity_ids，需人工确认归属或交给 LLM 回填。",
                "count": float(len(group)),
                "target": f"t|{scope}|{typ}",
                **({"sample": sample} if sample else {}),
            }
        )
    limit = len(types) + 40
    for pair in pairs:
        if len(inbox) >= limit:
            break
        left = by_id.get(pair.a)
        right = by_id.get(pair.b)
        if left is None or right is None:
            continue
        inbox.append(
            {
                "id": f"inbox-merge|{scope}|{pair.a}|{pair.b}",
                "kind": "merge",
                "type": _graph_type(left.type),
                "title": f"疑似重复档案：{left.name} ↔ {right.name}",
                "note": f"评分 {pair.score:.2f} · " + " / ".join(pair.reasons),
                "count": pair.score,
                "score": pair.score,
                "target": f"e|{scope}|{pair.a}",
                "target2": f"e|{scope}|{pair.b}",
            }
        )
    for entry in entities:
        if entry.archived or entry.merged_into:
            continue
        note, flagged = review_inbox_note(entry, now)
        if not flagged:
            continue
        inbox.append(
            {
                "id": f"inbox-review|{scope}|{entry.id}",
                "kind": "review",
                "type": _graph_type(entry.type),
                "title": "待复核档案：" + _graph_name(entry.name, entry.id),
                "note": note,
                "count": 1,
                "target": f"e|{scope}|{entry.id}",
            }
        )
    return inbox


def review_inbox_note(entry: Entry, now: datetime) -> tuple[str, bool]:
    """健康队列的说明文案；图谱统计与收件箱共用。"""
    note = (entry.review_note or "").strip()
    if entry.review == REVIEW_CONFLICT:
        if not note:
            note = "档案正文与证据不一致"
        if entry.review_patch:
            note += " · 已有修正建议，打开详情确认"
        return note, True
    if entry.review == REVIEW_UNVERIFIED:
        return note or "证据中没能确认档案正文", True
    if entry.review == REVIEW_STALE:
        return note or "时效信息需要重新核对", True
    if entry.review == REVIEW_DANGLING:
        return note or "关系或归属指向了不存在的档案", True
    if entry.review == REVIEW_THIN:
        return note or "档案信息过少，建议补充或合并", True
    if entry.review == REVIEW_AMBIGUOUS:
        return note or "需要人工确认", True
    if entry.stale_after is not None and not now < entry.stale_after:
        day = entry.stale_after.astimezone(UTC).strftime("%Y-%m-%d")
        return f"时效信息可能已过期（有效期至 {day}）", True
    return "", False


def _count_review(entries: list[Entry], now: datetime) -> int:
    count = 0
    for entry in entries:
        if entry.archived or entry.merged_into or entry.kind != KIND_ENTITY:
            continue
        if review_inbox_note(entry, now)[1]:
            count += 1
    return count


def _graph_types(entities: list[Entry], loose: list[Entry]) -> list[str]:
    present: set[str] = set()
    for entry in entities:
        present.add(_graph_type(entry.type))
    for point in loose:
        present.add(_graph_type(point.type))
    result: list[str] = []
    for typ in GRAPH_TYPE_ORDER:
        if typ in present:
            result.append(typ)
            present.discard(typ)
    result.extend(sorted(present))
    return result


def _graph_type(value: str) -> str:
    text = (value or "").strip().lower()
    return text or "note"


def _graph_type_label(typ: str) -> str:
    return GRAPH_TYPE_LABELS.get(typ, typ)


def _scope_kind(scope: str) -> str:
    return "group" if scope.lower().endswith("@chatroom") else "direct"


def _graph_name(primary: str, fallback: str) -> str:
    text = (primary or "").strip()
    return text or fallback


def _truncate(value: str, limit: int) -> str:
    text = (value or "").strip()
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit]


def _limit_list(values: list[str], limit: int) -> list[str]:
    if limit <= 0 or len(values) <= limit:
        return list(values)
    return list(values[:limit])


def _entry_day(entry: Entry) -> str:
    if entry.created_at is None:
        return ""
    return entry.created_at.astimezone(UTC).strftime("%Y-%m-%d")


def _compact(node: dict) -> dict:
    """去掉空值字段，模拟 Go 的 ``omitempty``（``flags``/``archived`` 始终保留）。"""
    result: dict = {}
    for key, value in node.items():
        if key in ("flags", "archived"):
            result[key] = value
            continue
        if value is None:
            continue
        if isinstance(value, str) and value == "":
            continue
        if isinstance(value, (list, dict)) and not value:
            continue
        if isinstance(value, bool) and value is False:
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0:
            continue
        result[key] = value
    return result
