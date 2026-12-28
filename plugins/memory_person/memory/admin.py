"""管理页的业务层：列表、搜索、详情、编辑、归档、删除、回滚、合并、复核、挂靠。

这里不依赖 AstrBot，方便单测直接调用；``main.py`` 只负责把 HTTP 请求里的
字段取出来、做管理员校验，再交给这些函数。写操作的语义参考作者本人的
wx-bot 控制台实现。
"""

from __future__ import annotations

import copy
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from . import graph as graph_builder
from .backup import backup_scope, prune_backups
from .config import resolve_archive_data_dir
from .model import (
    KIND_POINT,
    REVIEW_KINDS,
    Entry,
    format_time,
    normalize_review,
    sanitize_id,
)
from .scope import (
    SCOPE_MODE_CANONICAL,
    SCOPE_MODE_UMO,
    canonical_scope_key,
    logical_group_id,
    normalize_scope_key,
    parse_scope,
    scope_equivalent,
    validate_scope_value,
)
from .store import MemoryStore

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
MAX_QUERY_BYTES = 1024
MAX_REVISIONS_IN_DETAIL = 50


class AdminError(ValueError):
    """管理页操作失败（参数或数据问题）。"""


# 管理页读接口的服务端缓存：按 (store root, scope, version, 参数) 失效。
# 写操作会 bump store 的 version，因此无需手工清理；缓存只限制条目数防止无限增长。
_CACHE_LIMIT = 64
_LIST_CACHE: dict[tuple, dict] = {}
_GRAPH_CACHE: dict[tuple, dict] = {}
_CACHE_LOCK = threading.Lock()


def _root_key(store: MemoryStore) -> str:
    try:
        return str(store.root.resolve())
    except OSError:
        return str(store.root.absolute())


def _cache_lookup(cache: dict[tuple, dict], key: tuple) -> dict | None:
    with _CACHE_LOCK:
        value = cache.get(key)
        return copy.deepcopy(value) if value is not None else None


def _cache_store(cache: dict[tuple, dict], key: tuple, value: dict) -> None:
    with _CACHE_LOCK:
        if key not in cache and len(cache) >= _CACHE_LIMIT:
            cache.pop(next(iter(cache)))
        # 存副本：调用方可能修改本次返回的对象。
        cache[key] = copy.deepcopy(value)


def clear_admin_caches() -> None:
    """清空管理页读缓存（测试或配置热更新时可调用）。"""
    with _CACHE_LOCK:
        _LIST_CACHE.clear()
        _GRAPH_CACHE.clear()


def is_admin(username: str | None, admin_username: str | None) -> bool:
    """Dashboard 是单用户模型：登录名等于配置里的 dashboard.username 即管理员。"""
    if not username or not admin_username:
        return False
    return username.strip() == admin_username.strip()


ARCHIVE_SCOPE_NAMES_FILENAME = "scope_names.json"
MAX_SCOPE_NAME_CHARS = 120
MAX_SCOPE_NAME_KEY_CHARS = 512


def _clean_scope_name(value: object) -> str:
    if not isinstance(value, str):
        return ""
    chars: list[str] = []
    for char in value:
        code = ord(char)
        chars.append(" " if code < 0x20 or code == 0x7F else char)
    text = " ".join("".join(chars).split())
    return text[:MAX_SCOPE_NAME_CHARS].rstrip()


def _scope_names_path(
    store: MemoryStore | None,
    archive_data_dir: str | Path | None = None,
) -> Path | None:
    if archive_data_dir is not None and str(archive_data_dir).strip():
        return Path(archive_data_dir) / ARCHIVE_SCOPE_NAMES_FILENAME
    if store is None:
        return None
    base = store.root.parent
    try:
        canonical = resolve_archive_data_dir(base)
    except Exception:  # noqa: BLE001 - 配置损坏时按默认兄弟目录推导
        canonical = base.parent / "message_archive"
    candidates = [
        canonical,
        base / "message_archive",
        store.root / "message_archive",
    ]
    for candidate in candidates:
        path = candidate / ARCHIVE_SCOPE_NAMES_FILENAME
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return canonical / ARCHIVE_SCOPE_NAMES_FILENAME


def read_archive_scope_names(
    store: MemoryStore | None = None,
    *,
    archive_data_dir: str | Path | None = None,
) -> dict[str, str]:
    """只读 message_archive 的 ``scope_names.json``；缺失/坏 JSON 返回空映射。"""
    path = _scope_names_path(store, archive_data_dir)
    if path is None:
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    names: dict[str, str] = {}
    for scope, value in raw.items():
        if not isinstance(scope, str):
            continue
        key = scope.strip()
        if not key or len(key) > MAX_SCOPE_NAME_KEY_CHARS:
            continue
        if isinstance(value, dict):
            name = _clean_scope_name(value.get("name"))
        elif isinstance(value, str):
            name = _clean_scope_name(value)
        else:
            name = ""
        if name:
            names[key] = name
    return names


def _scope_identity(scope: str) -> tuple[str, str, str, bool] | None:
    """拆 scope 为 (platform, kind, session, structured)；用于有限规范化匹配。"""
    text = (scope or "").strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered.startswith("legacy:"):
        text = text[len("legacy:") :].strip()
        if not text:
            return None
    parts = text.split(":", 2)
    if len(parts) == 3:
        platform = parts[0].strip()
        message_type = parts[1].strip().lower()
        session = parts[2].strip()
        if not platform or not message_type or not session:
            return None
        if "group" in message_type or session.endswith("@chatroom"):
            kind = "group"
            session = logical_group_id(session)
        elif any(
            token in message_type for token in ("friend", "private", "direct")
        ):
            kind = "private"
        else:
            kind = "unknown"
        return (platform, kind, session, True)
    if text.endswith("@chatroom"):
        return ("", "group", text, False)
    return ("", "unknown", text, False)


def _identities_match(
    target: tuple[str, str, str, bool],
    candidate: tuple[str, str, str, bool],
) -> bool:
    platform_a, kind_a, session_a, structured_a = target
    platform_b, kind_b, session_b, structured_b = candidate
    if session_a != session_b or kind_a != kind_b:
        return False
    if structured_a and structured_b:
        return platform_a == platform_b
    return True


def _lookup_scope_name(
    scope: str,
    names: Mapping[str, str] | None,
    scope_map: Mapping[str, str] | None = None,
) -> str:
    """优先精确匹配 scope；必要时按 scope_map/规范化形式匹配，歧义时不猜。"""
    if not names:
        return ""
    text = (scope or "").strip()
    if not text:
        return ""
    exact = names.get(text)
    if isinstance(exact, str) and exact.strip():
        return exact.strip()
    if scope_map:
        mapped = str(scope_map.get(text, "") or "").strip()
        if mapped:
            value = names.get(mapped)
            if isinstance(value, str) and value.strip():
                return value.strip()
        # 反向：当前是 canonical，索引里保留旧会话键。
        reverse_matches = [
            str(names[str(old)]).strip()
            for old, new in scope_map.items()
            if (
                str(new).strip() == text
                or scope_equivalent(str(new).strip(), text)
            )
            and isinstance(old, str)
            and isinstance(names.get(str(old).strip()), str)
            and str(names[str(old).strip()]).strip()
        ]
        if len(reverse_matches) == 1:
            return reverse_matches[0]
    target = _scope_identity(text)
    if target is None:
        return ""
    matched_names: list[str] = []
    for candidate_scope, candidate_name in names.items():
        candidate = _scope_identity(candidate_scope)
        if candidate is None:
            continue
        if _identities_match(target, candidate) or scope_equivalent(
            text, candidate_scope
        ):
            cleaned = str(candidate_name or "").strip()
            if cleaned and cleaned not in matched_names:
                matched_names.append(cleaned)
    if len(matched_names) == 1:
        return matched_names[0]
    return ""


def scope_label(
    scope: str,
    *,
    names: Mapping[str, str] | None = None,
    scope_map: Mapping[str, str] | None = None,
) -> str:
    """把 scope 变成可读标签；优先用归档名称索引，找不到再回退短 id。"""
    text = (scope or "").strip()
    if not text:
        return ""
    archive_name = _lookup_scope_name(text, names, scope_map)
    if archive_name:
        return archive_name
    if text.startswith("legacy:"):
        return "旧会话 " + text[len("legacy:") :]
    parts = text.split(":")
    if len(parts) >= 3:
        message_type = parts[1].lower()
        session = parts[2]
        if "group" in message_type:
            return "群 " + _short(session)
        if "friend" in message_type or "private" in message_type:
            return "私聊 " + _short(session)
    return text


def _short(value: str, length: int = 12) -> str:
    return value if len(value) <= length else value[:length] + "…"


def validate_scope(scope: str) -> str:
    try:
        return validate_scope_value(scope, what="scope")
    except ValueError as exc:
        raise AdminError(str(exc)) from exc


def validate_id(entry_id: str) -> str:
    wanted = sanitize_id(entry_id)
    if not wanted:
        raise AdminError("id 不合法")
    return wanted


def validate_query(query: str) -> str:
    text = (query or "").strip()
    if len(text.encode("utf-8")) > MAX_QUERY_BYTES:
        raise AdminError("搜索词过长（上限 1024 字节）")
    return text


def page_args(limit: Any, offset: Any, default_page_size: int) -> tuple[int, int]:
    try:
        size = int(limit) if limit not in (None, "") else default_page_size
    except (TypeError, ValueError):
        size = default_page_size
    try:
        start = int(offset) if offset not in (None, "") else 0
    except (TypeError, ValueError):
        start = 0
    return max(1, min(size, MAX_PAGE_SIZE)), max(0, start)


# ---------- 读 ----------


def enabled_scope_set(enabled: list[str]) -> set[str]:
    return {item.strip() for item in (enabled or []) if item and item.strip()}


def _group_scope_ids(
    scopes: list[str],
    *,
    canonical_hint: set[str] | None = None,
    scope_mode: str = SCOPE_MODE_CANONICAL,
) -> list[dict[str, Any]]:
    """把同一逻辑会话的 scope（旧 UMO / unique_session / 稳定键 / bare）归并。

    返回 ``[{display, aliases, members}]``；``display`` 是行/图谱使用的 id，
    ``aliases`` 含所有等价写法（首项为 display），供管理页与星系页按任一旧
    scope 请求时仍能匹配到同一行。
    """
    unique: list[str] = []
    seen: set[str] = set()
    for item in scopes:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            unique.append(text)
    hint = {str(item).strip() for item in (canonical_hint or set()) if str(item).strip()}
    if scope_mode == SCOPE_MODE_UMO:
        return [
            {"display": scope, "aliases": [scope], "members": [scope]}
            for scope in sorted(unique)
        ]

    groups: dict[str, list[str]] = {}
    for scope in unique:
        key = canonical_scope_key(scope) or scope
        groups.setdefault(key, []).append(scope)

    # 无结构（bare id / legacy:）的键若与某个唯一稳定键等价，并入该组。
    def _is_canonical_key(key: str) -> bool:
        info = parse_scope(key)
        return bool(
            info is not None
            and info.structured
            and info.kind in ("group", "private")
            and canonical_scope_key(key) == key
        )

    structured_keys = [key for key in groups if _is_canonical_key(key)]
    for key in list(groups):
        if _is_canonical_key(key):
            continue
        matches = [
            candidate
            for candidate in structured_keys
            if scope_equivalent(key, candidate)
            or any(scope_equivalent(member, candidate) for member in groups[key])
        ]
        if len(matches) == 1 and matches[0] != key:
            groups[matches[0]].extend(groups.pop(key))

    result: list[dict[str, Any]] = []
    for key, members in groups.items():
        members = sorted(dict.fromkeys(members))
        # 稳定键本身在 store/enabled 里真实存在（或它就是某个原始 scope）时，
        # 用它做 display；否则保留原始 scope，避免改写既有线上行 id。
        prefer_key = key in hint or key in members
        if prefer_key:
            display = key
        else:
            display = members[0]
        aliases: list[str] = []
        for item in [display, key, *members]:
            if item and item not in aliases:
                aliases.append(item)
        result.append(
            {"display": display, "aliases": aliases, "members": members}
        )
    result.sort(key=lambda group: group["display"])
    return result


def _scope_enabled_in(group: Mapping[str, Any], enabled: list[str]) -> bool:
    wanted = [item for item in (enabled or []) if item and item.strip()]
    if not wanted:
        return False
    names = list(group.get("aliases") or []) + list(group.get("members") or [])
    if any(name in wanted for name in names):
        return True
    return any(
        scope_equivalent(name, target) for name in names for target in wanted
    )


def update_enabled_scopes(
    enabled: list[str],
    scope: str,
    turn_on: bool,
    *,
    scope_mode: str = SCOPE_MODE_CANONICAL,
) -> list[str]:
    """按逻辑会话增删摘要开关，兼容开关列表里残留的旧 UMO / unique_session 键。"""
    items = [str(item).strip() for item in (enabled or []) if str(item).strip()]
    text = (scope or "").strip()
    if scope_mode == SCOPE_MODE_UMO:
        names = set(items)
        if turn_on:
            names.add(text)
        else:
            names.discard(text)
        return sorted(names)
    target = normalize_scope_key(text, scope_mode) or text
    kept = [
        item
        for item in items
        if item != target and item != text and not scope_equivalent(item, target)
    ]
    if turn_on:
        kept.append(target)
    return sorted(set(kept))


def scope_rows(
    store: MemoryStore,
    enabled: list[str],
    *,
    archive_data_dir: str | Path | None = None,
    scope_map: Mapping[str, str] | None = None,
    scope_mode: str = SCOPE_MODE_CANONICAL,
) -> list[dict]:
    """store 里已有的 scope 与已开启的 scope 取并集（按逻辑会话归并）。"""
    store_scopes = list(store.scopes())
    enabled_list = [str(item).strip() for item in (enabled or []) if str(item).strip()]
    names = set(store_scopes) | enabled_scope_set(enabled_list)
    archive_names = read_archive_scope_names(
        store, archive_data_dir=archive_data_dir
    )
    groups = _group_scope_ids(
        sorted(names),
        canonical_hint=set(store_scopes) | set(enabled_list),
        scope_mode=scope_mode,
    )
    rows: list[dict] = []
    for group in groups:
        display = group["display"]
        rows.append(
            {
                "id": display,
                "label": scope_label(
                    display, names=archive_names, scope_map=scope_map
                ),
                "enabled": _scope_enabled_in(group, enabled_list),
                "count": len(store.list_entries(display, include_archived=True)),
                "aliases": list(group["aliases"]),
            }
        )
    return rows


def _count_entry_files(scope_path: Path) -> int:
    total = 0
    for sub in ("entities", "points"):
        directory = scope_path / sub
        if directory.is_dir():
            total += sum(1 for path in directory.rglob("*.md") if path.is_file())
    return total


def list_entries(
    store: MemoryStore,
    scope: str,
    *,
    query: str = "",
    archived: bool = False,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
    kind: str = "",
) -> dict:
    """列表 + 搜索（简单子串匹配）。"""
    scope = validate_scope(scope)
    text = validate_query(query).lower()
    wanted_kind = (kind or "").strip().lower()
    cache_key = (
        "list",
        _root_key(store),
        scope,
        store.version(scope),
        text,
        bool(archived),
        int(limit),
        int(offset),
        wanted_kind,
    )
    cached = _cache_lookup(_LIST_CACHE, cache_key)
    if cached is not None:
        return cached
    entries = store.list_entries(scope, include_archived=archived)
    if wanted_kind:
        entries = [entry for entry in entries if entry.kind == wanted_kind]
    if text:
        entries = [entry for entry in entries if text in _haystack(entry)]
    total = len(entries)
    page = entries[offset : offset + limit]
    result = {
        "scope": scope,
        "total": total,
        "limit": limit,
        "offset": offset,
        "entries": [_row(entry) for entry in page],
    }
    _cache_store(_LIST_CACHE, cache_key, result)
    return result


def _haystack(entry: Entry) -> str:
    return "\n".join(
        [
            entry.name,
            entry.summary,
            entry.content,
            " ".join(entry.tags),
        ]
    ).lower()


def _row(entry: Entry) -> dict:
    return {
        "id": entry.id,
        "kind": entry.kind,
        "type": entry.type,
        "name": entry.name or entry.id,
        "summary": entry.summary,
        "tags": list(entry.tags),
        "archived": entry.archived,
        "mergedInto": entry.merged_into,
        "createdAt": format_time(entry.created_at),
        "updatedAt": format_time(entry.effective_updated_at()),
    }


def entry_to_dict(entry: Entry) -> dict:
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
        "archived": entry.archived,
    }


def entry_detail(store: MemoryStore, scope: str, entry_id: str) -> dict:
    scope = validate_scope(scope)
    wanted = validate_id(entry_id)
    entry = store.get_entry(scope, wanted)
    if entry is None:
        raise AdminError("记忆不存在")
    payload = entry_to_dict(entry)
    revisions = store.revisions(scope, wanted)
    payload["revisions"] = revisions[:MAX_REVISIONS_IN_DETAIL]
    payload["revisionTotal"] = len(revisions)
    return payload


def revisions(store: MemoryStore, scope: str, entry_id: str) -> dict:
    scope = validate_scope(scope)
    wanted = validate_id(entry_id)
    return {"scope": scope, "id": wanted, "revisions": store.revisions(scope, wanted)}


def graph_payload(
    store: MemoryStore,
    scope: str,
    *,
    now: datetime | None = None,
    overview: bool = False,
    limit: int | None = None,
    archive_data_dir: str | Path | None = None,
    scope_map: Mapping[str, str] | None = None,
    scope_mode: str = SCOPE_MODE_CANONICAL,
) -> dict:
    scope = validate_scope(scope)
    if not store.scope_exists(scope):
        raise AdminError("这个会话没有记忆数据")
    archive_names = read_archive_scope_names(
        store, archive_data_dir=archive_data_dir
    )
    label = scope_label(scope, names=archive_names, scope_map=scope_map)
    if now is None:
        now_key = "auto:" + datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
    else:
        moment = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        now_key = moment.astimezone(timezone.utc).isoformat()
    cache_key = (
        "graph",
        _root_key(store),
        scope,
        store.version(scope),
        bool(overview),
        int(limit) if limit is not None else None,
        label,
        str(scope_mode or ""),
        tuple(sorted((str(k), str(v)) for k, v in (scope_map or {}).items())),
        now_key,
    )
    cached = _cache_lookup(_GRAPH_CACHE, cache_key)
    if cached is not None:
        return cached
    entries = store.list_entries(scope, include_archived=True)
    payload = {
        "generatedAt": graph_builder.generated_at(now),
        "scopes": [],
    }
    if entries:
        graph = graph_builder.build_graph(
            scope,
            label,
            entries,
            now=now,
        )
        if overview:
            graph = graph_builder.overview_graph(
                graph,
                graph_builder.DEFAULT_OVERVIEW_LIMIT if limit is None else limit,
            )
        payload["scopes"].append(graph)
    _cache_store(_GRAPH_CACHE, cache_key, payload)
    return payload


def graph_catalog(
    store: MemoryStore,
    now: datetime | None = None,
    *,
    archive_data_dir: str | Path | None = None,
    scope_map: Mapping[str, str] | None = None,
    scope_mode: str = SCOPE_MODE_CANONICAL,
) -> dict:
    scopes = list(store.scopes())
    archive_names = read_archive_scope_names(
        store, archive_data_dir=archive_data_dir
    )
    groups = _group_scope_ids(
        scopes, canonical_hint=set(scopes), scope_mode=scope_mode
    )
    items: list[dict] = []
    for group in groups:
        display = group["display"]
        item = graph_builder.catalog_scope(
            display,
            scope_label(display, names=archive_names, scope_map=scope_map),
        )
        item["aliases"] = list(group["aliases"])
        items.append(item)
    return {
        "generatedAt": graph_builder.generated_at(now),
        "scopes": items,
    }


# ---------- 写 ----------


def edit_entry(store: MemoryStore, scope: str, entry_id: str, content: str) -> dict:
    scope = validate_scope(scope)
    wanted = validate_id(entry_id)
    try:
        entry = store.edit_body(scope, wanted, content or "")
    except Exception as exc:  # noqa: BLE001 - 统一成 AdminError 给前端
        raise AdminError(str(exc)) from exc
    return {"ok": True, "entry": _row(entry)}


def archive_entry(store: MemoryStore, scope: str, entry_id: str, archived: bool) -> dict:
    scope = validate_scope(scope)
    wanted = validate_id(entry_id)
    try:
        entry = store.set_archived(scope, wanted, bool(archived))
    except Exception as exc:  # noqa: BLE001
        raise AdminError(str(exc)) from exc
    return {"ok": True, "entry": _row(entry)}


def delete_entry(store: MemoryStore, scope: str, entry_id: str) -> dict:
    scope = validate_scope(scope)
    wanted = validate_id(entry_id)
    try:
        store.delete(scope, wanted)
    except Exception as exc:  # noqa: BLE001
        raise AdminError(str(exc)) from exc
    return {"ok": True}


def restore_entry(store: MemoryStore, scope: str, entry_id: str, revision: str) -> dict:
    scope = validate_scope(scope)
    wanted = validate_id(entry_id)
    try:
        entry = store.restore_revision(scope, wanted, revision or "")
    except Exception as exc:  # noqa: BLE001
        raise AdminError(str(exc)) from exc
    return {"ok": True, "entry": _row(entry)}


def merge_entries(
    store: MemoryStore,
    scope: str,
    from_id: str,
    into_id: str,
    note: str = "",
    keep_backups: int = 10,
) -> dict:
    scope = validate_scope(scope)
    source = validate_id(from_id)
    target = validate_id(into_id)
    try:
        backup = backup_scope(
            store,
            scope,
            f"管理页合并：{source} → {target}" + (f"（{note}）" if note else ""),
            suffix="manual",
        )
        store.merge(scope, source, target, note or "")
        prune_backups(store.root, keep_backups)
    except Exception as exc:  # noqa: BLE001
        raise AdminError(str(exc)) from exc
    return {"ok": True, "backup": backup.name}


def review_entry(
    store: MemoryStore,
    scope: str,
    entry_id: str,
    review: str,
    note: str = "",
) -> dict:
    scope = validate_scope(scope)
    wanted = validate_id(entry_id)
    kind = normalize_review(review)
    if (review or "").strip() and not kind:
        raise AdminError(f"review 必须是 {'/'.join(REVIEW_KINDS)} 之一")
    try:
        entry = store.mark_review(scope, wanted, kind, note or "")
    except Exception as exc:  # noqa: BLE001
        raise AdminError(str(exc)) from exc
    return {"ok": True, "entry": _row(entry)}


def link_entry(
    store: MemoryStore,
    scope: str,
    point_id: str,
    entity: str = "",
    detach: bool = False,
) -> dict:
    """挂靠/摘除一条记忆点的归属档案（只允许 point）。"""
    scope = validate_scope(scope)
    wanted = validate_id(point_id)
    entry = store.get_entry(scope, wanted)
    if entry is None:
        raise AdminError("记忆点不存在")
    if entry.kind != KIND_POINT:
        raise AdminError("只能修改记忆点的归属")
    target = sanitize_id(entity)
    if not detach and not target:
        raise AdminError("需要目标档案 entity")
    ids = list(entry.entity_ids)
    if detach:
        ids = [item for item in ids if item != target]
    elif target not in ids:
        ids.append(target)
    try:
        updated = store.attach_entity_ids(scope, wanted, ids)
    except Exception as exc:  # noqa: BLE001
        raise AdminError(str(exc)) from exc
    return {"ok": True, "entry": _row(updated)}
