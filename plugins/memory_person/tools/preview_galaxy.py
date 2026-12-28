#!/usr/bin/env python3
"""记忆星系页本地预览服务（默认合成数据；可选只读加载真实快照）。

用法::

    python plugins/memory_person/tools/preview_galaxy.py
    python plugins/memory_person/tools/preview_galaxy.py --host 127.0.0.1 --port 8790
    python plugins/memory_person/tools/preview_galaxy.py --snapshot /path/to/snapshot
    python plugins/memory_person/tools/preview_galaxy.py --data-dir /path/to/memory_person

默认在内存里生成 5 个合成 scope（主 scope 约 4500 个节点、2 万多条边），不连接
AstrBot、不读写真实数据。传入 ``--snapshot``（包含 ``memory_person/`` 与
``message_archive/`` 的快照根目录）或 ``--data-dir``（``memory_person`` 数据目录）
时，只读加载快照里全部真实 scope，使用 ``message_archive/scope_names.json`` 与
``memory.admin.scope_label`` 解析显示名，并沿用 ``build_graph`` / ``overview_graph``
生成图谱；写接口只在内存里模拟并标记只读，绝不写入快照目录。

服务会静态提供修改后的 ``views/memory/galaxy.html`` / ``index.html`` 及其
assets，按真实插件的 API 路径返回图谱/列表数据；所有接口直接放行鉴权。
默认端口 8790 被占用时自动顺延到下一个可用端口。

预览里的编辑 / 归档 / 删除 / 合并 / 复核 / 链接 / 会话开关等写操作都是
「草稿 / 预览态」，默认持久化到独立的预览覆盖层（JSON 原子写，带版本与时间戳、
损坏降级与 TTL 清理），重启服务后仍在，且始终与正式记忆库物理隔离；可用
``--state-dir`` 指定目录，``--no-persist`` 退回纯内存模式。

视图入口与 ``galaxy.html`` 的 URL 参数一致：``?mode=2d|3d`` 切换 2D/3D，
``?layout=force|community`` 切换自由力导向 / 社区分区；
``/api/preview/options`` 会返回这些预置入口和合成数据集摘要。
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import random
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from memory import admin as memory_admin  # noqa: E402
from memory.graph import (  # noqa: E402
    DEFAULT_OVERVIEW_LIMIT,
    build_graph,
    catalog_scope,
    generated_at,
    overview_graph,
)
from memory.model import (  # noqa: E402
    KIND_ENTITY,
    KIND_POINT,
    Entry,
    Relation,
    format_time,
    parse_time,
)
from memory.preview_overlay import (  # noqa: E402
    DEFAULT_OVERLAY_TTL_SECONDS,
    PreviewOverlayStore,
)
from memory.store import MemoryStore  # noqa: E402

UTC = timezone.utc
VIEW_ROOT = PLUGIN_ROOT / "views" / "memory"
API_BASE = "/api/v1/plugins/extensions/memory_person/"
TYPES = ("person", "event", "topic", "place", "item")
TYPE_LABELS = {
    "person": "人物",
    "event": "事件",
    "topic": "话题",
    "place": "地点",
    "item": "物品",
    "note": "其他",
}
RELATION_KINDS = ("同伴", "合作", "关联", "邻近")
MAIN_SCOPE = "preview_demo:GroupMessage:demo-main"
READ_ONLY_MESSAGE = "真实快照只读预览：修改只作为预览草稿保存，不会写入快照目录或正式记忆库"
PREVIEW_OVERLAY_FILENAME = "preview_overlay.json"

SCOPE_SPECS = (
    {
        "id": MAIN_SCOPE,
        "label": "合成演示群 · 主群（大图）",
        "entities": 650,
        "points": 3850,
        "clusters": 24,
        "seed": 20261215,
        "mentions": 6,
        "relations": 10,
    },
    {
        "id": "preview_demo:GroupMessage:demo-club",
        "label": "合成演示群 · 兴趣小组",
        "entities": 90,
        "points": 360,
        "clusters": 6,
        "seed": 20261216,
        "mentions": 4,
        "relations": 5,
    },
    {
        "id": "preview_demo:GroupMessage:demo-family",
        "label": "合成演示群 · 家庭群",
        "entities": 36,
        "points": 120,
        "clusters": 4,
        "seed": 20261217,
        "mentions": 3,
        "relations": 4,
    },
    {
        "id": "preview_demo:FriendMessage:demo-friend",
        "label": "合成演示 · 私聊会话",
        "entities": 12,
        "points": 30,
        "clusters": 2,
        "seed": 20261218,
        "mentions": 2,
        "relations": 2,
    },
    {
        "id": "preview_demo:GroupMessage:demo-tiny",
        "label": "合成演示群 · 小组",
        "entities": 4,
        "points": 8,
        "clusters": 1,
        "seed": 20261219,
        "mentions": 2,
        "relations": 1,
    },
)


def resolve_snapshot_paths(path: str | Path) -> tuple[Path, Path | None, Path]:
    """把 ``--snapshot`` / ``--data-dir`` 解析为 (快照根, 群名归档目录, memory_person 数据目录)。

    支持两种布局：

    - 快照根：包含 ``memory_person/``（可选 ``message_archive/``）；
    - 直接传入 ``memory_person`` 数据目录：群名索引取同级 ``message_archive/``。

    这里只做路径布局识别，不做 scope 名称猜测；scope → 群名匹配统一交给
    ``memory.admin.read_archive_scope_names`` 与 ``memory.admin.scope_label``。
    """
    raw = Path(path).expanduser().resolve()
    if not raw.is_dir():
        raise FileNotFoundError(f"快照目录不存在：{raw}")
    if (raw / "memory_person").is_dir():
        snapshot_root = raw
        store_root = raw / "memory_person"
        archive_dir = raw / "message_archive"
    else:
        store_root = raw
        snapshot_root = raw.parent if raw.name == "memory_person" else raw
        archive_dir = raw.parent / "message_archive"
    if not archive_dir.is_dir():
        archive_dir = None
    return snapshot_root, archive_dir, store_root


def _as_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off", ""):
            return False
    return default


def _int_value(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _synthetic_entries(
    scope_id: str,
    *,
    entity_count: int,
    point_count: int,
    cluster_count: int,
    seed: int,
    mentions: int,
    relations: int,
    now: datetime,
) -> list[Entry]:
    """生成确定性的合成条目：多类型、多簇、关系/提及/未归档/待复核混合。"""
    rng = random.Random(seed)
    entries: list[Entry] = []
    clusters: list[list[Entry]] = []
    cluster_count = max(1, min(cluster_count, entity_count))
    base_size, remainder = divmod(entity_count, cluster_count)
    entity_number = 0

    for cluster_index in range(cluster_count):
        size = base_size + (1 if cluster_index < remainder else 0)
        tag = f"合成主题{cluster_index + 1:02d}"
        members: list[Entry] = []
        for position in range(size):
            entity_number += 1
            entry_id = f"ent{entity_number:04d}"
            type_index = cluster_index % len(TYPES)
            if position % 5 == 0:
                type_index = (type_index + 1 + (position // 5) % (len(TYPES) - 1)) % len(TYPES)
            typ = TYPES[type_index]
            days_ago = rng.randint(2, 70)
            created = now - timedelta(days=days_ago, hours=rng.randint(0, 20), minutes=rng.randint(0, 59))
            entry = Entry(
                id=entry_id,
                kind=KIND_ENTITY,
                type=typ,
                name=f"合成{TYPE_LABELS[typ]}{cluster_index + 1:02d}-{position + 1:02d}",
                summary=f"{tag} 的合成档案 {entry_id}",
                content=f"这是 {tag} 里的合成档案 {entry_id}，仅用于本地预览。",
                tags=[tag],
                confidence=round(rng.uniform(0.35, 0.98), 3),
                source="preview-synthetic",
                author="preview",
                scope=scope_id,
                created_at=created,
                updated_at=created,
            )
            entries.append(entry)
            members.append(entry)
        clusters.append(members)

    # 显式关系只在簇内连接，保证 community 折叠得到多个独立簇。
    for cluster_index, members in enumerate(clusters):
        if len(members) < 2:
            continue
        steps = min(max(1, relations), len(members) - 1)
        for position, entry in enumerate(members):
            links: list[Relation] = []
            for step in range(1, steps + 1):
                target = members[(position + step) % len(members)]
                links.append(
                    Relation(
                        to=target.id,
                        kind=RELATION_KINDS[(position + step + cluster_index) % len(RELATION_KINDS)],
                        note=f"{cluster_index + 1:02d} 号簇内合成关系",
                    )
                )
            entry.relations = links

    # 少量重复名称/待复核/归档，供健康审核队列预览。
    if clusters and len(clusters[0]) >= 2:
        duplicate = clusters[0][1]
        duplicate.name = clusters[0][0].name
        duplicate.type = clusters[0][0].type
        duplicate.created_at = clusters[0][0].created_at
        duplicate.updated_at = clusters[0][0].updated_at
    if len(clusters) > 1 and clusters[1]:
        clusters[1][0].review = "stale"
        clusters[1][0].review_note = "合成预览：时效信息需要重新核对"
    if len(clusters) > 2 and clusters[2]:
        clusters[2][0].review = "conflict"
        clusters[2][0].review_note = "合成预览：档案正文与证据不一致"
        clusters[2][0].review_patch = "合成预览：建议把冲突描述改成更保守的版本。"

    # 记忆点：一部分挂靠多个档案，一部分未归档；时间跨度覆盖 7/30/60 天。
    for point_index in range(1, point_count + 1):
        point_id = f"pt{point_index:04d}"
        bucket = point_index % 10
        if bucket == 0:
            days_ago = rng.randint(0, 6)
        elif bucket in (1, 2, 3):
            days_ago = rng.randint(7, 29)
        else:
            days_ago = rng.randint(30, 60)
        created = now - timedelta(
            days=days_ago,
            hours=rng.randint(0, 20),
            minutes=rng.randint(0, 59),
        )
        is_loose = point_index % 6 == 0
        if is_loose:
            typ = TYPES[point_index % len(TYPES)]
            entry = Entry(
                id=point_id,
                kind=KIND_POINT,
                type=typ,
                name=f"合成待归档{TYPE_LABELS[typ]}点{point_index:04d}",
                summary=f"未归档的合成记忆点 {point_id}",
                content=f"这是第 {point_index} 条合成未归档记忆点，仅用于预览健康队列。",
                tags=["未归档", f"主题{point_index % 7:02d}"],
                confidence=round(rng.uniform(0.2, 0.85), 3),
                source="preview-synthetic",
                author="preview",
                scope=scope_id,
                created_at=created,
                updated_at=created,
                archived=point_index % 67 == 0,
            )
            entries.append(entry)
            continue

        members = clusters[(point_index + rng.randint(0, cluster_count - 1)) % cluster_count]
        primary = members[rng.randrange(len(members))]
        wanted = min(max(1, mentions), len(members))
        chosen = [primary]
        remaining = [item for item in members if item is not primary]
        if wanted > 1 and remaining:
            chosen.extend(rng.sample(remaining, min(wanted - 1, len(remaining))))
        typ = primary.type
        cluster_tag = primary.tags[0] if primary.tags else "合成主题"
        entry = Entry(
            id=point_id,
            kind=KIND_POINT,
            type=typ,
            name=f"{cluster_tag}·合成记忆点{point_index:04d}",
            summary=f"{cluster_tag} 的合成证据 {point_id}",
            content=f"第 {point_index} 条合成记忆点，关联了 {len(chosen)} 个簇内档案。",
            tags=[cluster_tag],
            entity_ids=[item.id for item in chosen],
            confidence=round(rng.uniform(0.3, 0.98), 3),
            source="preview-synthetic",
            author="preview",
            scope=scope_id,
            created_at=created,
            updated_at=created,
            archived=point_index % 131 == 0,
        )
        entries.append(entry)
    return entries


@dataclass
class PreviewScope:
    id: str
    label: str
    entries: list[Entry] = field(default_factory=list)
    enabled: bool = True
    read_only: bool = False


def _entry_row(entry: Entry) -> dict:
    return {
        "id": entry.id,
        "kind": entry.kind,
        "type": entry.type,
        "name": entry.name or entry.id,
        "summary": entry.summary,
        "tags": list(entry.tags),
        "archived": bool(entry.archived),
        "mergedInto": entry.merged_into,
        "createdAt": format_time(entry.created_at),
        "updatedAt": format_time(entry.effective_updated_at()),
    }


def _entry_detail(entry: Entry) -> dict:
    return {
        "id": entry.id,
        "kind": entry.kind,
        "type": entry.type,
        "name": entry.name,
        "aliases": list(entry.aliases),
        "keys": list(entry.keys),
        "summary": entry.summary,
        "content": entry.content,
        "tags": list(entry.tags),
        "participants": list(entry.participants),
        "entityIds": list(entry.entity_ids),
        "relations": [relation.to_dict() for relation in entry.relations],
        "mergedInto": entry.merged_into,
        "review": entry.review,
        "reviewNote": entry.review_note,
        "reviewPatch": entry.review_patch,
        "checkedAt": format_time(entry.checked_at),
        "staleAfter": format_time(entry.stale_after),
        "failedChecks": entry.failed_checks,
        "pinned": entry.pinned,
        "confidence": entry.confidence,
        "source": entry.source,
        "author": entry.author,
        "evidence": entry.evidence,
        "createdAt": format_time(entry.created_at),
        "updatedAt": format_time(entry.effective_updated_at()),
        "archived": bool(entry.archived),
        "revisions": [],
        "revisionTotal": 0,
    }


class PreviewState:
    """内存里的合成数据 + mock 接口实现；线程安全，便于预览服务多线程处理。"""

    def __init__(
        self,
        now: datetime | None = None,
        *,
        snapshot: str | Path | None = None,
        state_dir: str | Path | None = None,
        overlay_ttl_seconds: float | None = DEFAULT_OVERLAY_TTL_SECONDS,
        overlay_clock=None,
        overlay_logger: logging.Logger | None = None,
    ) -> None:
        moment = now or datetime.now(UTC)
        self.now = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
        self.scopes: dict[str, PreviewScope] = {}
        self.mode = "synthetic"
        self.read_only = False
        self.snapshot_root: Path | None = None
        self.archive_dir: Path | None = None
        self._store: MemoryStore | None = None
        self._overlay: PreviewOverlayStore | None = None
        if snapshot is not None:
            self._load_snapshot(snapshot)
        else:
            for spec in SCOPE_SPECS:
                entries = _synthetic_entries(
                    spec["id"],
                    entity_count=spec["entities"],
                    point_count=spec["points"],
                    cluster_count=spec["clusters"],
                    seed=spec["seed"],
                    mentions=spec["mentions"],
                    relations=spec["relations"],
                    now=self.now,
                )
                self.scopes[spec["id"]] = PreviewScope(
                    id=spec["id"],
                    label=spec["label"],
                    entries=entries,
                    enabled=True,
                )
            self.main_scope = MAIN_SCOPE
        self._lock = threading.RLock()
        self._full: dict[str, dict] = {}
        self._overviews: dict[tuple[str, int], dict] = {}
        if state_dir is not None:
            self._setup_overlay(
                state_dir,
                ttl_seconds=overlay_ttl_seconds,
                clock=overlay_clock,
                logger=overlay_logger,
            )

    def _setup_overlay(
        self,
        state_dir: str | Path,
        *,
        ttl_seconds: float | None,
        clock=None,
        logger: logging.Logger | None = None,
    ) -> None:
        """加载并应用预览覆盖层；覆盖层目录与正式记忆库物理隔离。"""
        path = Path(state_dir) / PREVIEW_OVERLAY_FILENAME
        source_key = self.mode
        if self.mode == "snapshot" and self.snapshot_root is not None:
            source_key = f"snapshot:{self.snapshot_root}"
        overlay = PreviewOverlayStore(
            path,
            ttl_seconds=ttl_seconds,
            now=self.now,
            clock=clock,
            source=source_key,
            logger=logger,
        )
        self._overlay = overlay
        self._apply_overlay()

    def _apply_overlay(self) -> None:
        overlay = self._overlay
        if overlay is None:
            return
        for scope_id, info in overlay.created_scopes().items():
            if scope_id not in self.scopes:
                self.scopes[scope_id] = PreviewScope(
                    id=scope_id,
                    label=str(info.get("label") or scope_id),
                    entries=[],
                    enabled=bool(info.get("enabled", True)),
                    read_only=self.read_only,
                )
        for scope_id, ps in self.scopes.items():
            enabled = overlay.scope_enabled(scope_id)
            if enabled is not None:
                ps.enabled = enabled
            overrides = overlay.entry_overrides(scope_id)
            if not overrides:
                continue
            kept: list[Entry] = []
            for entry in ps.entries:
                override = overrides.get(entry.id)
                if override is None:
                    kept.append(entry)
                    continue
                if override.get("deleted"):
                    continue
                self._apply_entry_override(entry, override)
                kept.append(entry)
            ps.entries = kept

    @staticmethod
    def _apply_entry_override(entry: Entry, override: dict) -> None:
        for key, value in (override.get("fields") or {}).items():
            if key == "entity_ids":
                entry.entity_ids = [str(item) for item in value] if isinstance(value, list) else []
            elif hasattr(entry, key):
                setattr(entry, key, value)
        stamp = parse_time(str(override.get("entry_updated_at") or ""))
        if stamp is not None:
            entry.updated_at = stamp

    def _persist_entry(self, scope_id: str, entry: Entry) -> None:
        if self._overlay is None:
            return
        self._overlay.record_entry(
            scope_id,
            entry.id,
            {
                "content": entry.content,
                "archived": bool(entry.archived),
                "review": entry.review,
                "review_note": entry.review_note,
                "entity_ids": list(entry.entity_ids),
                "merged_into": entry.merged_into,
            },
            entry_updated_at=entry.updated_at,
        )

    def _persist_deleted(self, scope_id: str, entry_id: str) -> None:
        if self._overlay is None:
            return
        self._overlay.record_entry(scope_id, entry_id, None, deleted=True)

    def _persist_scope(self, scope_id: str, enabled: bool, *, created: bool = False, label: str | None = None) -> None:
        if self._overlay is None:
            return
        if created:
            self._overlay.record_created_scope(scope_id, label or scope_id, enabled)
        self._overlay.record_scope_enabled(scope_id, enabled)

    def _overlay_summary(self) -> dict:
        if self._overlay is None:
            return {"enabled": False}
        return self._overlay.stats()

    def _load_snapshot(self, snapshot: str | Path) -> None:
        """只读加载快照里的全部 memory_person scope。"""
        snapshot_root, archive_dir, store_root = resolve_snapshot_paths(snapshot)
        store = MemoryStore(store_root)
        archive_names = memory_admin.read_archive_scope_names(
            store, archive_data_dir=archive_dir
        )
        rows: list[PreviewScope] = []
        for scope_id in store.scopes():
            entries = store.list_entries(scope_id, include_archived=True)
            if not entries:
                continue
            label = memory_admin.scope_label(scope_id, names=archive_names) or scope_id
            rows.append(
                PreviewScope(
                    id=scope_id,
                    label=label,
                    entries=entries,
                    enabled=True,
                    read_only=True,
                )
            )
        if not rows:
            raise ValueError(f"快照里没有可预览的记忆 scope：{store_root}")
        # 主演示 scope 取条目最多的真实 scope；同数量时按 id 稳定排序。
        rows.sort(key=lambda item: (-len(item.entries), item.id))
        self.scopes = {item.id: item for item in rows}
        self.main_scope = rows[0].id
        self.mode = "snapshot"
        self.read_only = True
        self.snapshot_root = snapshot_root
        self.archive_dir = archive_dir
        self._store = store

    # ---------- graph ----------

    def _find_scope(self, scope_id: str) -> PreviewScope | None:
        with self._lock:
            return self.scopes.get(scope_id)

    def _invalidate(self, scope_id: str) -> None:
        self._full.pop(scope_id, None)
        for key in [key for key in self._overviews if key[0] == scope_id]:
            self._overviews.pop(key, None)

    def scope_graph(self, scope_id: str, *, overview: bool = False, limit: int | None = None) -> dict | None:
        ps = self._find_scope(scope_id)
        if ps is None or not ps.entries:
            return None
        with self._lock:
            graph = self._full.get(scope_id)
            if graph is None:
                snapshot = list(ps.entries)
                graph = build_graph(scope_id, ps.label, snapshot, now=self.now)
                self._full[scope_id] = graph
            if not overview:
                return graph
            wanted = DEFAULT_OVERVIEW_LIMIT if limit is None else limit
            wanted = max(1, min(5000, wanted))
            cached = self._overviews.get((scope_id, wanted))
            if cached is None:
                cached = overview_graph(graph, wanted)
                self._overviews[(scope_id, wanted)] = cached
            return cached

    def graph_catalog(self) -> dict:
        with self._lock:
            scopes = [
                catalog_scope(ps.id, ps.label)
                for ps in self.scopes.values()
                if ps.entries
            ]
        return {"generatedAt": generated_at(self.now), "scopes": scopes}

    def graph_payload(self, scope_id: str, *, overview: bool = False, limit: int | None = None) -> dict:
        graph = self.scope_graph(scope_id, overview=overview, limit=limit)
        return {
            "generatedAt": generated_at(self.now),
            "scopes": [graph] if graph else [],
        }

    def _scope_rows(self) -> list[dict]:
        with self._lock:
            return [
                {
                    "id": ps.id,
                    "label": ps.label,
                    "entries": len(ps.entries),
                    "enabled": ps.enabled,
                    "readOnly": ps.read_only,
                }
                for ps in self.scopes.values()
            ]

    def health_payload(self) -> dict:
        with self._lock:
            main_ps = self.scopes.get(self.main_scope)
            main_graph = self._full.get(self.main_scope)
            payload: dict[str, object] = {
                "ok": True,
                "mode": self.mode,
                "readOnly": self.read_only,
                "scopes": len(self.scopes),
                "mainScope": self.main_scope,
                "mainEntries": len(main_ps.entries) if main_ps else 0,
                "modes": ["3d", "2d"],
                "layouts": ["force", "community"],
                "scopeList": self._scope_rows(),
                "overlay": self._overlay_summary(),
            }
            if main_graph is not None:
                payload["mainNodes"] = len(main_graph.get("nodes") or [])
                payload["mainEdges"] = len(main_graph.get("edges") or [])
        return payload

    def preview_options(self) -> dict:
        """预览入口：2D/3D 与布局模式的预置 URL，方便直接打开验收。"""
        # 保证主演示 scope 的摘要可用（已预热时直接命中缓存）。
        self.scope_graph(self.main_scope)
        base = "/galaxy.html?scope=" + quote(self.main_scope, safe="")
        presets = [
            {"id": "3d-force", "label": "3D · 自由力导向", "url": base + "&mode=3d&layout=force"},
            {"id": "2d-force", "label": "2D · 自由力导向", "url": base + "&mode=2d&layout=force"},
            {"id": "2d-community", "label": "2D · 社区分区", "url": base + "&mode=2d&layout=community"},
            {"id": "3d-community", "label": "3D · 社区分区", "url": base + "&mode=3d&layout=community"},
        ]
        summary: dict[str, object] = {
            "mode": self.mode,
            "readOnly": self.read_only,
            "mainScope": self.main_scope,
            "scopes": len(self.scopes),
        }
        with self._lock:
            main_graph = self._full.get(self.main_scope)
            if main_graph:
                nodes = main_graph.get("nodes") or []
                summary.update(
                    nodes=len(nodes),
                    edges=len(main_graph.get("edges") or []),
                    communities=len({
                        str(node.get("community"))
                        for node in nodes
                        if int(node.get("layer") or 0) >= 2 and node.get("community")
                    }),
                    clusters=len(main_graph.get("clusters") or []),
                    days=len((main_graph.get("stats") or {}).get("days") or []),
                )
        return {
            "ok": True,
            "mode": self.mode,
            "readOnly": self.read_only,
            "mainScope": self.main_scope,
            "modes": ["3d", "2d"],
            "layouts": [
                {"id": "force", "label": "自由力导向"},
                {"id": "community", "label": "社区分区"},
            ],
            "query": {
                "scope": "scope id；默认主演示 scope " + self.main_scope,
                "mode": "3d | 2d",
                "layout": "force | community",
                "hops": "1 | 2 | all",
                "edge": "smart | all | none",
                "labels": "0 隐藏标签",
            },
            "scopeList": self._scope_rows(),
            "presets": presets,
            "dataset": summary,
            "overlay": self._overlay_summary(),
        }

    # ---------- management APIs ----------

    def scopes_payload(self) -> dict:
        with self._lock:
            rows = [
                {
                    "id": ps.id,
                    "label": ps.label,
                    "enabled": ps.enabled,
                    "count": len(ps.entries),
                    "readOnly": ps.read_only,
                }
                for ps in self.scopes.values()
            ]
        return {
            "scopes": rows,
            "pageSize": 50,
            "graphEnabled": True,
            "isAdmin": True,
            "readOnly": self.read_only,
        }

    def _entry_list(self, scope_id: str) -> list[Entry]:
        ps = self.scopes.get(scope_id)
        return list(ps.entries) if ps else []

    def list_entries(self, params: dict) -> dict:
        scope_id = str(params.get("scope") or "")
        query = str(params.get("q") or "").strip().lower()
        include_archived = _as_bool(params.get("archived"), False)
        kind = str(params.get("kind") or "").strip().lower()
        limit = max(1, min(200, _int_value(params.get("limit"), 50)))
        offset = max(0, _int_value(params.get("offset"), 0))
        with self._lock:
            entries = self._entry_list(scope_id)
            if not include_archived:
                entries = [entry for entry in entries if not entry.archived]
            if kind:
                entries = [entry for entry in entries if entry.kind == kind]
            if query:
                entries = [
                    entry
                    for entry in entries
                    if query
                    in "\n".join(
                        [entry.name, entry.summary, entry.content, " ".join(entry.tags)]
                    ).lower()
                ]
            entries.sort(
                key=lambda entry: (
                    -(
                        entry.effective_updated_at().timestamp()
                        if entry.effective_updated_at()
                        else 0
                    ),
                    entry.id,
                )
            )
            total = len(entries)
            page = entries[offset : offset + limit]
            rows = [_entry_row(entry) for entry in page]
        return {
            "scope": scope_id,
            "total": total,
            "limit": limit,
            "offset": offset,
            "entries": rows,
        }

    def _get_entry(self, scope_id: str, entry_id: str) -> Entry | None:
        for entry in self._entry_list(scope_id):
            if entry.id == entry_id:
                return entry
        return None

    def entry_detail(self, params: dict) -> dict:
        scope_id = str(params.get("scope") or "")
        entry_id = str(params.get("id") or "")
        with self._lock:
            entry = self._get_entry(scope_id, entry_id)
            if entry is None:
                raise KeyError("记忆不存在")
            detail = _entry_detail(entry)
            revisions: list[str] = []
            if self._store is not None:
                revisions = self._store.revisions(scope_id, entry.id)
            detail["revisions"] = revisions[:50]
            detail["revisionTotal"] = len(revisions)
            return detail

    def revisions_payload(self, params: dict) -> dict:
        scope_id = str(params.get("scope") or "")
        entry_id = str(params.get("id") or "")
        revisions: list[str] = []
        if self._store is not None:
            revisions = self._store.revisions(scope_id, entry_id)
        return {
            "scope": scope_id,
            "id": entry_id,
            "revisions": revisions,
        }

    def mutate(self, action: str, payload: dict) -> dict:
        scope_id = str(payload.get("scope") or "")
        entry_id = str(payload.get("id") or "")

        def done(extra: dict | None = None) -> dict:
            result: dict = {"ok": True}
            if extra:
                result.update(extra)
            if self.read_only:
                result["readOnly"] = True
                result["message"] = READ_ONLY_MESSAGE
            return result

        with self._lock:
            if action == "scope":
                target = str(payload.get("scope") or "").strip()
                if not target:
                    raise ValueError("缺少 scope")
                ps = self.scopes.get(target)
                created = False
                if ps is None:
                    if self.read_only:
                        raise ValueError("真实快照只读预览：不能新增会话")
                    ps = PreviewScope(id=target, label="合成新会话", entries=[], enabled=True)
                    self.scopes[target] = ps
                    created = True
                ps.enabled = _as_bool(payload.get("enabled"), True)
                self._persist_scope(target, ps.enabled, created=created, label=ps.label)
                return done()
            ps = self.scopes.get(scope_id)
            if ps is None:
                raise ValueError("这个会话没有记忆数据")
            if action == "restore":
                return done()
            if action == "merge":
                source = self._get_entry(scope_id, str(payload.get("from") or ""))
                target = self._get_entry(scope_id, str(payload.get("into") or ""))
                if source is None or target is None:
                    raise ValueError("待合并的档案不存在")
                source.merged_into = target.id
                self._invalidate(scope_id)
                self._persist_entry(scope_id, source)
                return done()
            entry = self._get_entry(scope_id, entry_id)
            if entry is None:
                raise ValueError("记忆不存在")
            if action == "edit":
                entry.content = str(payload.get("content") or "")
                entry.updated_at = datetime.now(UTC)
                self._invalidate(scope_id)
                self._persist_entry(scope_id, entry)
                return done({"entry": _entry_row(entry)})
            if action == "archive":
                entry.archived = _as_bool(payload.get("archived"), False)
                entry.updated_at = datetime.now(UTC)
                self._invalidate(scope_id)
                self._persist_entry(scope_id, entry)
                return done({"entry": _entry_row(entry)})
            if action == "delete":
                ps.entries = [item for item in ps.entries if item.id != entry_id]
                self._invalidate(scope_id)
                self._persist_deleted(scope_id, entry_id)
                return done()
            if action == "review":
                entry.review = str(payload.get("review") or "")
                entry.review_note = str(payload.get("note") or "")
                entry.updated_at = datetime.now(UTC)
                self._invalidate(scope_id)
                self._persist_entry(scope_id, entry)
                return done({"entry": _entry_row(entry)})
            if action == "link":
                entity_id = str(payload.get("entity") or "").strip()
                detach = _as_bool(payload.get("detach"), False)
                if detach:
                    entry.entity_ids = [item for item in entry.entity_ids if item != entity_id]
                elif entity_id and entity_id not in entry.entity_ids:
                    entry.entity_ids.append(entity_id)
                entry.updated_at = datetime.now(UTC)
                self._invalidate(scope_id)
                self._persist_entry(scope_id, entry)
                return done({"entry": _entry_row(entry)})
        raise ValueError(f"未知操作：{action}")


class PreviewServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True
    preview_state: PreviewState


class PreviewHandler(BaseHTTPRequestHandler):
    server_version = "GalaxyPreview/1.0"

    @property
    def state(self) -> PreviewState:
        return self.server.preview_state

    def log_message(self, fmt: str, *args) -> None:  # 保持后台日志简洁
        sys.stderr.write("[preview] " + (fmt % args) + "\n")

    # ---------- helpers ----------

    def _send_bytes(self, status: int, body: bytes, content_type: str, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_error_json(self, message: str, status: int = 400) -> None:
        self._send_json({"error": message}, status=status)

    def _static_file(self, raw_path: str) -> None:
        if raw_path in ("/", ""):
            raw_path = "/galaxy.html"
        rel = raw_path.lstrip("/")
        root = VIEW_ROOT.resolve()
        target = (root / rel).resolve()
        if target != root and root not in target.parents:
            self._send_error_json("not found", 404)
            return
        if not target.is_file():
            self._send_error_json("not found", 404)
            return
        suffix = target.suffix.lower()
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".json": "application/json; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".woff2": "font/woff2",
        }.get(suffix) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        try:
            body = target.read_bytes()
        except OSError:
            self._send_error_json("read failed", 500)
            return
        self._send_bytes(200, body, ctype, cache="no-cache")

    def _route(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = {key: values[-1] for key, values in parse_qs(parsed.query, keep_blank_values=True).items()}
        if path == "/api/preview/health":
            self._send_json(self.state.health_payload())
            return
        if path in ("/api/preview/options", "/api/preview/presets"):
            self._send_json(self.state.preview_options())
            return
        if path.startswith(API_BASE) or path in ("/api/memory/graph", "/graph"):
            if path.startswith(API_BASE):
                route = path[len(API_BASE):]
                if route == "graph":
                    route = "api/memory/graph"
            else:
                route = "api/memory/graph"
            if method == "GET":
                self._handle_api_get(route, query)
            elif method == "POST":
                self._handle_api_post(route)
            else:
                self._send_error_json("method not allowed", 405)
            return
        if method in ("GET", "HEAD"):
            self._static_file(path)
            return
        self._send_error_json("not found", 404)

    def _handle_api_get(self, route: str, query: dict) -> None:
        try:
            if route == "api/memory/graph":
                if query.get("catalog") == "1":
                    self._send_json(self.state.graph_catalog())
                    return
                scope_id = str(query.get("scope") or "")
                overview = str(query.get("overview") or "").strip().lower() in ("1", "true", "yes")
                limit_raw = query.get("limit")
                limit = None
                if limit_raw not in (None, ""):
                    try:
                        limit = int(limit_raw)
                    except (TypeError, ValueError):
                        limit = None
                if not scope_id:
                    self._send_error_json("缺少 scope", 400)
                    return
                self._send_json(self.state.graph_payload(scope_id, overview=overview, limit=limit))
                return
            if route == "scopes":
                self._send_json(self.state.scopes_payload())
                return
            if route == "entries":
                self._send_json(self.state.list_entries(query))
                return
            if route == "entry":
                self._send_json(self.state.entry_detail(query))
                return
            if route == "revisions":
                self._send_json(self.state.revisions_payload(query))
                return
            self._send_error_json("not found", 404)
        except KeyError as exc:
            self._send_error_json(str(exc.args[0]) if exc.args else "not found", 404)
        except ValueError as exc:
            self._send_error_json(str(exc), 400)
        except Exception as exc:  # noqa: BLE001 - 预览服务返回可读错误
            self._send_error_json(f"preview error: {exc}", 500)

    def _read_payload(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(max(0, min(length, 2_000_000))) if length else b""
        if not raw:
            return {}
        text = raw.decode("utf-8", errors="replace")
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype or text.lstrip().startswith("{"):
            try:
                data = json.loads(text or "{}")
            except json.JSONDecodeError:
                data = {}
            return data if isinstance(data, dict) else {}
        parsed = parse_qs(text, keep_blank_values=True)
        return {key: values[-1] for key, values in parsed.items()}

    def _handle_api_post(self, route: str) -> None:
        payload = self._read_payload()
        aliases = {
            "memory/edit": "edit",
            "memory/archive": "archive",
            "memory/delete": "delete",
            "memory/restore": "restore",
            "memory/merge": "merge",
            "memory/review": "review",
            "memory/link": "link",
            "edit": "edit",
            "archive": "archive",
            "delete": "delete",
            "restore": "restore",
            "merge": "merge",
            "review": "review",
            "link": "link",
            "scope": "scope",
        }
        action = aliases.get(route)
        if action is None:
            self._send_error_json("not found", 404)
            return
        try:
            self._send_json(self.state.mutate(action, payload))
        except ValueError as exc:
            self._send_error_json(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            self._send_error_json(f"preview error: {exc}", 500)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._route("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._route("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._route("POST")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Allow", "GET, HEAD, POST, OPTIONS")
        self.end_headers()


def _default_overlay_dir(source: str | Path | None) -> Path:
    """预览覆盖层的默认目录：优先环境变量，其次插件数据目录，最后用户目录。"""
    env = os.environ.get("MEMORY_PERSON_PREVIEW_STATE")
    if env:
        return Path(env).expanduser()
    if source:
        try:
            snapshot_root, _archive, store_root = resolve_snapshot_paths(source)
        except (FileNotFoundError, ValueError):
            snapshot_root = None
            store_root = None
        if snapshot_root is not None and store_root is not None:
            # 放在插件数据目录下独立子目录里，绝不能落进正式 memory 库。
            candidate = snapshot_root / "preview_state"
            try:
                candidate.resolve().relative_to(Path(store_root).resolve())
            except ValueError:
                return candidate
            return Path(store_root).resolve().parent / "preview_state"
    return Path.home() / ".astrbot" / "memory_person_preview"


def create_server(
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    now: datetime | None = None,
    attempts: int = 20,
    warm: bool = True,
    snapshot: str | Path | None = None,
    state_dir: str | Path | None = None,
    overlay_ttl_seconds: float | None = DEFAULT_OVERLAY_TTL_SECONDS,
    overlay_clock=None,
    overlay_logger: logging.Logger | None = None,
) -> tuple[PreviewServer, int]:
    """绑定端口并返回 (server, actual_port)；port 被占用时顺延。"""
    state = PreviewState(
        now,
        snapshot=snapshot,
        state_dir=state_dir,
        overlay_ttl_seconds=overlay_ttl_seconds,
        overlay_clock=overlay_clock,
        overlay_logger=overlay_logger,
    )
    if warm:
        # 预热主 scope 的完整图谱，避免页面第一次请求等待布局数据生成。
        state.scope_graph(state.main_scope)
    ports = [port] if port == 0 or attempts <= 1 else [port + offset for offset in range(attempts)]
    last_error: OSError | None = None
    for candidate in ports:
        try:
            server = PreviewServer((host, candidate), PreviewHandler)
        except OSError as exc:
            last_error = exc
            continue
        server.preview_state = state
        actual = server.server_address[1]
        return server, actual
    raise OSError(f"无法绑定预览端口 {port}..{port + attempts - 1}: {last_error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="记忆星系页本地预览服务（默认合成数据；可选只读加载真实快照）"
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认 127.0.0.1")
    parser.add_argument("--port", type=int, default=8790, help="首选端口，默认 8790；占用时自动顺延")
    parser.add_argument("--no-warm", action="store_true", help="启动时不预热主 scope 图谱")
    parser.add_argument(
        "--snapshot",
        help="真实快照根目录（只读，包含 memory_person/ 与 message_archive/）",
    )
    parser.add_argument(
        "--data-dir",
        help="memory_person 数据目录（只读；群名索引取同级 message_archive/）",
    )
    parser.add_argument(
        "--state-dir",
        help=(
            "预览草稿覆盖层目录（持久化编辑/归档等写操作，与正式记忆库隔离）；"
            "默认见 --no-persist 说明，也可用环境变量 MEMORY_PERSON_PREVIEW_STATE 指定"
        ),
    )
    parser.add_argument(
        "--no-persist",
        action="store_true",
        help="关闭预览写操作的持久化，退回纯内存模式（重启即恢复原数据）",
    )
    parser.add_argument(
        "--overlay-ttl-hours",
        type=float,
        default=DEFAULT_OVERLAY_TTL_SECONDS / 3600.0,
        help="预览草稿覆盖层记录的过期小时数，默认 168（7 天）；<=0 表示不过期",
    )
    args = parser.parse_args(argv)
    if args.snapshot and args.data_dir:
        parser.error("--snapshot 与 --data-dir 只能指定一个")
    source = args.snapshot or args.data_dir
    if args.no_persist:
        state_dir = None
    else:
        state_dir = args.state_dir or _default_overlay_dir(source)
    overlay_ttl_seconds = max(0.0, float(args.overlay_ttl_hours)) * 3600.0
    try:
        server, actual_port = create_server(
            args.host,
            args.port,
            attempts=1 if args.port == 0 else 30,
            warm=not args.no_warm,
            snapshot=source,
            state_dir=state_dir,
            overlay_ttl_seconds=overlay_ttl_seconds,
        )
    except (OSError, ValueError) as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 1
    state = server.preview_state
    base = f"http://{args.host}:{actual_port}"
    scope_query = quote(state.main_scope, safe="")
    mode_text = "真实快照（只读）" if state.read_only else "合成数据"
    print(f"Memory Galaxy preview: {base}/galaxy.html ({mode_text})", flush=True)
    print(f"3D force preview:      {base}/galaxy.html?scope={scope_query}&mode=3d&layout=force", flush=True)
    print(f"2D force preview:      {base}/galaxy.html?scope={scope_query}&mode=2d&layout=force", flush=True)
    print(f"2D community preview:  {base}/galaxy.html?scope={scope_query}&mode=2d&layout=community", flush=True)
    print(f"3D community preview:  {base}/galaxy.html?scope={scope_query}&mode=3d&layout=community", flush=True)
    print(f"Memory admin preview:  {base}/index.html", flush=True)
    print(f"Preview health API:    {base}/api/preview/health", flush=True)
    print(f"Preview options API:   {base}/api/preview/options", flush=True)
    print(f"Preview scopes:        {len(state.scopes)} ({state.mode})", flush=True)
    print(f"Main scope:            {state.main_scope}", flush=True)
    overlay = state._overlay_summary()
    if overlay.get("enabled"):
        print(
            f"Preview overlay:       {overlay.get('path')} "
            f"(entries={overlay.get('entries')}, ttl={int(overlay.get('ttlSeconds') or 0)}s)",
            flush=True,
        )
    else:
        print("Preview overlay:       disabled (纯内存模式，重启即恢复)", flush=True)
    print("按 Ctrl+C 停止；后台运行时可直接结束该 python 进程。", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
