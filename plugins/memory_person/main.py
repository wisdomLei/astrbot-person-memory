"""AstrBot「记忆」插件：导入/检索、每日摘要、管理页与 3D 记忆星系。

- 注册 ``memory_search`` / ``memory_open`` 两个只读 LLM 工具，``memory_get`` 保留为别名；
- scope 由当前消息事件解析，模型不能传 scope；
- 存储是插件私有目录下的 markdown（兼容旧版记忆库格式）；
- 消息采集由独立插件 ``message_archive`` 负责，这里只读取其归档目录
  （读不到时回退旧 ``memory_person`` 消息目录）；
- 每日 04:00（可配置）离线摘要，生成实体档案与记忆点；
- 检索与提示词引导参考作者本人的 wx-bot：默认只给工具 + 系统提示引导；
  ``inject_count > 0`` 时才在每轮请求前检索并注入（``inject_budget_chars`` 字符预算）。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.agents import TextPart
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.web import error_response, json_response, request

try:  # AstrBot 以包的形式加载插件
    from .memory import admin
    from .memory.backup import list_backups, undo_latest
    from .memory.config import (
        Settings,
        SettingsError,
        load_settings,
        resolve_timezone,
    )
    from .memory.digest import DigestRunner
    from .memory.guidance import GUIDANCE_ANCHOR, build_guidance
    from .memory.ids import stable_point_id
    from .memory.llm import LLMClient
    from .memory.messages import MessageStore, local_day
    from .memory.model import KIND_POINT, WriteInput
    from .memory.scheduler import DigestScheduler
    from .memory.scope import (
        SCOPE_MODE_CANONICAL,
        SCOPE_MODE_UMO,
        is_scope_allowed,
        resolve_event_scope,
        scope_from_event,
    )
    from .memory.search import (
        InvalidArgs,
        MemoryService,
        ScopeNotAllowed,
        fit_query,
        render_injection,
    )
    from .memory.state import StateStore
    from .memory.store import MemoryStore, StoreError
except ImportError:  # 直接 `import main` 时（单测/离线验证）
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from memory import admin
    from memory.backup import list_backups, undo_latest
    from memory.config import (
        Settings,
        SettingsError,
        load_settings,
        resolve_timezone,
    )
    from memory.digest import DigestRunner
    from memory.guidance import GUIDANCE_ANCHOR, build_guidance
    from memory.ids import stable_point_id
    from memory.llm import LLMClient
    from memory.messages import MessageStore, local_day
    from memory.model import KIND_POINT, WriteInput
    from memory.scheduler import DigestScheduler
    from memory.scope import (
        SCOPE_MODE_CANONICAL,
        SCOPE_MODE_UMO,
        is_scope_allowed,
        resolve_event_scope,
        scope_from_event,
    )
    from memory.search import (
        InvalidArgs,
        MemoryService,
        ScopeNotAllowed,
        fit_query,
        render_injection,
    )
    from memory.state import StateStore
    from memory.store import MemoryStore, StoreError

PLUGIN_NAME = "memory_person"

_POINT_TYPES = ("person", "event", "topic", "place", "item")


def _tool_error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


class MemoryPersonPlugin(Star):
    """按会话检索旧记忆，并离线累积新记忆。"""

    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.config = config or {}
        self.settings: Settings | None = None
        self.service: MemoryService | None = None
        self.setup_error: str = ""
        self.messages: MessageStore | None = None
        self.state: StateStore | None = None
        self.runner: DigestRunner | None = None
        self.scheduler: DigestScheduler | None = None
        self.tz = timezone.utc
        self._setup_lock = threading.RLock()
        self._register_web_apis(context)

    # ---------- 管理页 Web API ----------

    def _register_web_apis(self, context: Context) -> None:
        routes = [
            (f"/{PLUGIN_NAME}/scopes", self.api_scopes, ["GET"], "记忆：scope 列表"),
            (f"/{PLUGIN_NAME}/scope", self.api_scope, ["POST"], "记忆：开关 scope"),
            (f"/{PLUGIN_NAME}/entries", self.api_entries, ["GET"], "记忆：列表与搜索"),
            (f"/{PLUGIN_NAME}/entry", self.api_entry, ["GET"], "记忆：条目详情"),
            (f"/{PLUGIN_NAME}/revisions", self.api_revisions, ["GET"], "记忆：修订列表"),
            (f"/{PLUGIN_NAME}/edit", self.api_edit, ["POST"], "记忆：编辑正文"),
            (f"/{PLUGIN_NAME}/archive", self.api_archive, ["POST"], "记忆：归档/恢复"),
            (f"/{PLUGIN_NAME}/delete", self.api_delete, ["POST"], "记忆：永久删除"),
            (f"/{PLUGIN_NAME}/restore", self.api_restore, ["POST"], "记忆：回滚修订"),
            (f"/{PLUGIN_NAME}/merge", self.api_merge, ["POST"], "记忆：合并档案"),
            (f"/{PLUGIN_NAME}/review", self.api_review, ["POST"], "记忆：人工复核"),
            (f"/{PLUGIN_NAME}/link", self.api_link, ["POST"], "记忆：挂靠记忆点"),
            (f"/{PLUGIN_NAME}/graph", self.api_graph, ["GET"], "记忆：图谱数据"),
            # 星系页沿用旧控制台路径写法，wrapper 只加 API base 前缀即可。
            (f"/{PLUGIN_NAME}/api/memory/graph", self.api_graph, ["GET"], "记忆：图谱数据"),
            (f"/{PLUGIN_NAME}/memory/edit", self.api_edit, ["POST"], "记忆：编辑正文"),
            (f"/{PLUGIN_NAME}/memory/archive", self.api_archive, ["POST"], "记忆：归档/恢复"),
            (f"/{PLUGIN_NAME}/memory/delete", self.api_delete, ["POST"], "记忆：永久删除"),
            (f"/{PLUGIN_NAME}/memory/merge", self.api_merge, ["POST"], "记忆：合并档案"),
            (f"/{PLUGIN_NAME}/memory/review", self.api_review, ["POST"], "记忆：人工复核"),
            (f"/{PLUGIN_NAME}/memory/link", self.api_link, ["POST"], "记忆：挂靠记忆点"),
        ]
        for route, handler, methods, desc in routes:
            try:
                context.register_web_api(route, handler, methods, desc)
            except Exception:  # noqa: BLE001 - 老版本宿主没有 Web API 时不影响插件
                logger.exception("memory_person: 注册 Web API %s 失败", route)

    def _admin_scope_kwargs(self) -> dict[str, Any]:
        settings = self.settings
        if settings is None:
            return {}
        return {
            "archive_data_dir": settings.archive_data_dir,
            "scope_map": settings.scope_map,
            "scope_mode": settings.scope_mode,
        }

    def _scope_mode(self) -> str:
        settings = self.settings
        if settings is None:
            return SCOPE_MODE_CANONICAL
        return str(getattr(settings, "scope_mode", SCOPE_MODE_CANONICAL) or SCOPE_MODE_CANONICAL)

    def _event_scope(self, event: object) -> str:
        """按 ``scope_mode`` 从事件解析 scope（默认稳定逻辑键，兼容旧 UMO）。"""
        mode = self._scope_mode()
        if mode == SCOPE_MODE_UMO:
            return scope_from_event(event)
        return resolve_event_scope(event, mode)

    def _store(self) -> MemoryStore:
        if self.service is None:
            self._setup()
        if self.service is not None:
            return self.service.store
        if self.settings is not None and not self.settings.enabled:
            raise RuntimeError("记忆插件已在配置中关闭")
        raise RuntimeError(self.setup_error or "记忆插件未初始化")

    def _dashboard_username(self) -> str:
        try:
            config = self.context.get_config()
        except Exception:  # noqa: BLE001 - 配置不可用时按非管理员处理
            return ""
        dashboard = config.get("dashboard", {}) if hasattr(config, "get") else {}
        if not isinstance(dashboard, dict):
            return ""
        return str(dashboard.get("username", "") or "")

    def _guard(self, *, write: bool):
        username = getattr(request, "username", None)
        if not username:
            return error_response("登录已失效，请刷新页面", status_code=401)
        if write and not admin.is_admin(username, self._dashboard_username()):
            return error_response("仅管理员可以修改记忆", status_code=403)
        return None

    @staticmethod
    async def _payload() -> dict:
        data = await request.json(default={})
        if isinstance(data, dict) and data:
            return data
        form = await request.form()
        return dict(form)

    @staticmethod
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

    def _api_error(self, exc: Exception):
        if isinstance(exc, admin.AdminError):
            return error_response(str(exc), status_code=400)
        if isinstance(exc, RuntimeError):
            return error_response(str(exc), status_code=503)
        logger.exception("memory_person: 管理接口失败")
        return error_response("操作失败，请查看插件日志", status_code=500)

    async def _enabled_scopes(self) -> list[str]:
        """当前开启的 scope（以 StateStore 为唯一事实源）。

        旧版把开关存在宿主 KV ``memory_scopes``；首次访问管理页时一次性并入
        ``state.json``（``legacy_kv_migrated`` 防止已关闭的旧键复活）。
        """
        state = self.state
        if state is None:
            return []
        if not state.legacy_kv_migrated:
            legacy: list[str] = []
            try:
                value = await self.get_kv_data("memory_scopes", [])
            except Exception:  # noqa: BLE001 - KV 不可用时按空列表迁移
                value = []
            if isinstance(value, list):
                legacy = [
                    str(item)
                    for item in value
                    if isinstance(item, str) and item.strip()
                ]
            try:
                added = await asyncio.to_thread(state.migrate_legacy_scopes, legacy)
                if added:
                    logger.info(
                        "memory_person: 已从旧 KV memory_scopes 迁移 %s 个开启的 scope",
                        added,
                    )
            except OSError as exc:
                logger.warning("memory_person: 迁移旧 memory_scopes 失败：%s", exc)
        return await asyncio.to_thread(state.enabled_scopes)

    async def api_scopes(self):
        denied = self._guard(write=False)
        if denied is not None:
            return denied
        try:
            store = self._store()
            enabled = await self._enabled_scopes()
            rows = await asyncio.to_thread(
                admin.scope_rows, store, enabled, **self._admin_scope_kwargs()
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        settings = self.settings
        return json_response(
            {
                "scopes": rows,
                "pageSize": settings.page_size if settings else admin.DEFAULT_PAGE_SIZE,
                "graphEnabled": bool(settings.graph_enabled) if settings else True,
                "isAdmin": admin.is_admin(
                    getattr(request, "username", None), self._dashboard_username()
                ),
            }
        )

    async def api_scope(self):
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            payload = await self._payload()
            scope = admin.validate_scope(str(payload.get("scope", "")))
            state = self.state
            if state is None:
                raise RuntimeError("记忆插件未初始化")
            # 首次写操作前先完成旧 KV memory_scopes 的一次性迁移。
            await self._enabled_scopes()
            enabled_flag = self._as_bool(payload.get("enabled"))
            await asyncio.to_thread(
                state.set_enabled,
                scope,
                enabled_flag,
                source="admin",
                note="管理页开关",
            )
            names = await asyncio.to_thread(state.enabled_scopes)
            # 兼容旧版本：仍把最新开启列表镜像回 KV（失败只告警，以 state 为准）。
            try:
                await self.put_kv_data("memory_scopes", sorted(names))
            except Exception as exc:  # noqa: BLE001
                logger.warning("memory_person: 同步 memory_scopes 到 KV 失败：%s", exc)
            store = self._store()
            rows = await asyncio.to_thread(
                admin.scope_rows, store, sorted(names), **self._admin_scope_kwargs()
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response({"ok": True, "scopes": rows})

    async def api_entries(self):
        denied = self._guard(write=False)
        if denied is not None:
            return denied
        try:
            store = self._store()
            settings = self.settings
            limit, offset = admin.page_args(
                request.query.get("limit", ""),
                request.query.get("offset", ""),
                settings.page_size if settings else admin.DEFAULT_PAGE_SIZE,
            )
            result = await asyncio.to_thread(
                admin.list_entries,
                store,
                request.query.get("scope", ""),
                query=request.query.get("q", ""),
                archived=self._as_bool(request.query.get("archived", "")),
                limit=limit,
                offset=offset,
                kind=request.query.get("kind", ""),
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    async def api_entry(self):
        denied = self._guard(write=False)
        if denied is not None:
            return denied
        try:
            result = await asyncio.to_thread(
                admin.entry_detail,
                self._store(),
                request.query.get("scope", ""),
                request.query.get("id", ""),
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    async def api_revisions(self):
        denied = self._guard(write=False)
        if denied is not None:
            return denied
        try:
            result = await asyncio.to_thread(
                admin.revisions,
                self._store(),
                request.query.get("scope", ""),
                request.query.get("id", ""),
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    async def api_graph(self):
        denied = self._guard(write=False)
        if denied is not None:
            return denied
        settings = self.settings
        if settings is not None and not settings.graph_enabled:
            return error_response("图谱已在插件配置中关闭", status_code=403)
        try:
            store = self._store()
            scope_options = self._admin_scope_kwargs()
            if request.query.get("catalog", "") == "1":
                result = await asyncio.to_thread(
                    admin.graph_catalog, store, **scope_options
                )
            else:
                overview_raw = str(request.query.get("overview", "")).strip().lower()
                limit_raw = request.query.get("limit", "")
                limit: int | None = None
                if limit_raw not in (None, ""):
                    try:
                        limit = int(limit_raw)
                    except (TypeError, ValueError):
                        limit = None
                result = await asyncio.to_thread(
                    admin.graph_payload,
                    store,
                    request.query.get("scope", ""),
                    overview=overview_raw in ("1", "true", "yes"),
                    limit=limit,
                    **scope_options,
                )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    async def api_edit(self):
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            payload = await self._payload()
            result = await asyncio.to_thread(
                admin.edit_entry,
                self._store(),
                str(payload.get("scope", "")),
                str(payload.get("id", "")),
                str(payload.get("content", "")),
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    async def api_archive(self):
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            payload = await self._payload()
            result = await asyncio.to_thread(
                admin.archive_entry,
                self._store(),
                str(payload.get("scope", "")),
                str(payload.get("id", "")),
                self._as_bool(payload.get("archived")),
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    async def api_delete(self):
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            payload = await self._payload()
            result = await asyncio.to_thread(
                admin.delete_entry,
                self._store(),
                str(payload.get("scope", "")),
                str(payload.get("id", "")),
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    async def api_restore(self):
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            payload = await self._payload()
            result = await asyncio.to_thread(
                admin.restore_entry,
                self._store(),
                str(payload.get("scope", "")),
                str(payload.get("id", "")),
                str(payload.get("revision", "")),
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    async def api_merge(self):
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            payload = await self._payload()
            result = await asyncio.to_thread(
                admin.merge_entries,
                self._store(),
                str(payload.get("scope", "")),
                str(payload.get("from", "")),
                str(payload.get("into", "")),
                str(payload.get("note", "") or ""),
                keep_backups=self.settings.backup_keep if self.settings else 10,
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    async def api_review(self):
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            payload = await self._payload()
            result = await asyncio.to_thread(
                admin.review_entry,
                self._store(),
                str(payload.get("scope", "")),
                str(payload.get("id", "")),
                str(payload.get("review", "") or ""),
                str(payload.get("note", "") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    async def api_link(self):
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            payload = await self._payload()
            result = await asyncio.to_thread(
                admin.link_entry,
                self._store(),
                str(payload.get("scope", "")),
                str(payload.get("id", "")),
                str(payload.get("entity", "") or ""),
                self._as_bool(payload.get("detach")),
            )
        except Exception as exc:  # noqa: BLE001
            return self._api_error(exc)
        return json_response(result)

    # ---------- 生命周期 ----------

    async def initialize(self) -> None:
        await asyncio.to_thread(self._setup)
        if self.scheduler is not None:
            await self.scheduler.start()

    async def terminate(self) -> None:
        if self.scheduler is not None:
            await self.scheduler.stop()
        self.scheduler = None
        self.runner = None
        self.messages = None
        self.state = None
        self.service = None
        self.settings = None

    def _setup(self) -> None:
        with self._setup_lock:
            self._setup_locked()

    def _setup_locked(self) -> None:
        if self.service is not None:
            return
        try:
            data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        except Exception as exc:  # noqa: BLE001 - 数据目录不可用时必须降级而不是崩插件
            self.setup_error = f"无法解析插件数据目录：{exc}"
            logger.error("memory_person: %s", self.setup_error)
            return
        archive_data_dir = None
        try:
            archive_data_dir = StarTools.get_data_dir("message_archive")
        except Exception:  # noqa: BLE001 - 老宿主/未装归档插件时按兄弟目录推导
            archive_data_dir = None
        try:
            settings = load_settings(
                self.config,
                data_dir,
                archive_data_dir=archive_data_dir,
            )
        except SettingsError as exc:
            self.setup_error = f"配置不合法：{exc}"
            logger.error("memory_person: %s", self.setup_error)
            return
        try:
            self.tz = resolve_timezone(settings.digest_timezone)
        except SettingsError as exc:
            logger.error("memory_person: %s，回退到宿主本地时区", exc)
            self.tz = datetime.now().astimezone().tzinfo or timezone.utc
        self.settings = settings
        if not settings.enabled:
            logger.info("memory_person: 插件已在配置中关闭，工具返回未启用")
            return
        store = MemoryStore(settings.store_root)
        try:
            stats = store.stats()
        except OSError as exc:
            self.setup_error = f"读取记忆库失败：{exc}"
            logger.error("memory_person: %s", self.setup_error)
            return
        if settings.scope_mode != SCOPE_MODE_UMO:
            try:
                report = store.migrate_all_aliases()
                if report["copied"] or report["revisions"] or report["extract"]:
                    logger.info(
                        "memory_person: 已把旧 scope 幂等迁移到稳定逻辑键（%s 个 scope，"
                        "复制条目 %s、修订 %s、天标记 %s，跳过已存在 %s）",
                        report["scopes"],
                        report["copied"],
                        report["revisions"],
                        report["extract"],
                        report["skipped"],
                    )
            except OSError as exc:
                # 迁移失败不影响读取：store/messages 会按等价旧 scope 回退读取。
                logger.error("memory_person: 旧 scope 迁移失败（仍可回退读取）：%s", exc)
        self.service = MemoryService(
            store,
            max_results=settings.max_results,
            max_result_bytes=settings.max_result_bytes,
            allowed_scopes=settings.allowed_scopes,
        )

        self.messages = MessageStore(
            settings.messages_root,
            fallbacks=settings.messages_fallback_dirs,
        )
        # 摘要开关统一由 StateStore 管理：即使关闭自动摘要，管理页开关与工具/
        # 引导语也要读同一份状态，否则关掉 scope 后工具和引导仍然生效。
        normalizer = (
            (lambda value: str(value or "").strip())
            if settings.scope_mode == SCOPE_MODE_UMO
            else None
        )
        state = StateStore(
            settings.state_file,
            settings.scope_enabled,
            scope_normalizer=normalizer,
        )
        added = state.bootstrap(store.logical_scopes(settings.scope_mode))
        if added:
            logger.info(
                "memory_person: 已导入会话首次启用每日摘要（%s 个 scope）", added
            )
        self.state = state
        if settings.digest_enabled:
            self.runner = DigestRunner(
                store,
                self.messages,
                state,
                LLMClient(self.context, settings),
                settings,
                logger=logger,
            )
            self.scheduler = DigestScheduler(
                self.runner, settings, self.tz, logger=logger
            )
        logger.info(
            "memory_person: 记忆库 %s（%s）；消息归档目录 %s（回退 %s）；摘要 %s",
            settings.store_root,
            stats,
            settings.messages_root,
            "、".join(str(item) for item in settings.messages_fallback_dirs) or "无",
            (
                f"每天 {settings.digest_hour:02d}:{settings.digest_minute:02d}"
                if settings.digest_enabled
                else "关闭"
            ),
        )

    def _ensure_service(self) -> MemoryService:
        if self.service is None:
            self._setup()
        if self.service is None:
            raise RuntimeError(self.setup_error or "记忆插件未初始化")
        if self.settings is not None and not self.settings.enabled:
            raise RuntimeError("记忆插件已在配置中关闭")
        return self.service

    def _scope_active(self, scope: str) -> bool:
        """工具与引导语的统一开关：全局 → allowed_scopes → 每 scope 开关。

        legacy scope 按只读约定仍可检索（历史数据可搜、不再
        参与新摘要）；其他 scope 沿用 opt-in，没有状态记录就视为关闭。
        """
        settings = getattr(self, "settings", None)
        if settings is None or not settings.enabled:
            return False
        if not scope:
            return False
        allowed = getattr(settings, "allowed_scopes", []) or []
        if not is_scope_allowed(scope, allowed):
            return False
        if scope.startswith("legacy:"):
            return True
        state = getattr(self, "state", None)
        if state is not None and not state.is_enabled(scope):
            return False
        return True

    # ---------- 手动写入（默认关闭） ----------

    @filter.llm_tool(name="memory_remember")
    async def memory_remember(
        self,
        event: AstrMessageEvent,
        content: str,
        type: str = "topic",
        name: str = "",
        summary: str = "",
    ) -> str:
        """把一条需要长期记住的信息写入当前会话的记忆库（默认关闭）。

        Args:
            content(string): 要记住的具体内容，保留时间、人物和原话。
            type(string): 对象类型，person/event/topic/place/item 之一。
            name(string): 归属对象名称；省略时从摘要或内容里取前 80 字。
            summary(string): 一句话摘要，省略时从内容里截取。
        """
        try:
            service = self._ensure_service()
            settings = self.settings
            if settings is None or not settings.remember_enabled:
                return _tool_error("memory_remember 已在插件配置中关闭")
            scope = self._event_scope(event)
            if not scope:
                return _tool_error("无法从当前会话解析记忆作用域")
            if not self._scope_active(scope):
                return _tool_error("当前会话未启用记忆")
            entry_type = (type or "topic").strip().lower()
            if entry_type not in _POINT_TYPES:
                return _tool_error("type 必须是 person/event/topic/place/item 之一")
            body = (content or "").strip()
            if not body:
                return _tool_error("content 不能为空")
            subject = (name or "").strip()[:80] or (summary or body).strip()[:80]
            headline = (summary or body).strip().replace("\n", " ")[:300]
            day = local_day(datetime.now(timezone.utc), self.tz)
            data = WriteInput(
                id=stable_point_id(day, scope, body),
                kind=KIND_POINT,
                type=entry_type,
                name=subject,
                summary=headline,
                content=body,
                author="会话内手动记忆",
                source="remember",
            )

            def _write():
                entity_id = service.store.lookup_name(scope, entry_type, subject)
                if entity_id:
                    data.entity_ids = [entity_id]
                return service.store.write_memory(scope, data)

            entry = await asyncio.to_thread(_write)
            return json.dumps({"ok": True, "id": entry.id}, ensure_ascii=False)
        except (InvalidArgs, ScopeNotAllowed) as exc:
            return _tool_error(str(exc))
        except (RuntimeError, StoreError) as exc:
            return _tool_error(str(exc))
        except Exception as exc:  # noqa: BLE001 - 工具不能把异常抛给对话循环
            logger.exception("memory_person: memory_remember 失败")
            return _tool_error(f"写入失败：{exc}")

    # ---------- LLM 工具 ----------

    @filter.llm_tool(name="memory_search")
    async def memory_search(
        self,
        event: AstrMessageEvent,
        query: str,
        limit: int | None = None,
    ) -> str:
        """在当前会话的记忆中按关键词搜索实体档案和记忆点，返回 ID 和摘要。

        结果是内部背景，不得原样输出或列举。只查询当前会话，不能用来列出全部记忆。

        Args:
            query(string): 具体关键词，例如人名、群名、事件、地点；不能为空。
            limit(number): 返回条数，1-20，省略时使用插件配置的默认值。
        """
        try:
            service = self._ensure_service()
            scope = self._event_scope(event)
            if not self._scope_active(scope):
                return _tool_error("当前会话未启用记忆")
            if not (query or "").strip():
                return _tool_error("请提供具体关键词")
            result = await asyncio.to_thread(service.search, scope, query, limit)
            return result.to_json()
        except (InvalidArgs, ScopeNotAllowed) as exc:
            return _tool_error(str(exc))
        except RuntimeError as exc:
            return _tool_error(str(exc))
        except Exception as exc:  # noqa: BLE001 - 工具不能把异常抛给对话循环
            logger.exception("memory_person: memory_search 失败")
            return _tool_error(f"检索失败：{exc}")

    @filter.llm_tool(name="memory_open")
    async def memory_open(self, event: AstrMessageEvent, id: str) -> str:
        """读取当前会话中一条记忆的完整内容与最近修订（memory_search 返回的 ID）。

        Args:
            id(string): 记忆 ID，例如 ent-... 或 pt-YYYYMMDD-...。
        """
        try:
            service = self._ensure_service()
            scope = self._event_scope(event)
            if not self._scope_active(scope):
                return _tool_error("当前会话未启用记忆")
            payload = await asyncio.to_thread(service.open, scope, id)
            if payload is None:
                return _tool_error("未找到该记忆（或已归档/已合并）")
            return json.dumps(payload, ensure_ascii=False)
        except (InvalidArgs, ScopeNotAllowed) as exc:
            return _tool_error(str(exc))
        except RuntimeError as exc:
            return _tool_error(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("memory_person: memory_open 失败")
            return _tool_error(f"读取失败：{exc}")

    @filter.llm_tool(name="memory_get")
    async def memory_get(self, event: AstrMessageEvent, id: str) -> str:
        """memory_open 的兼容别名：按 ID 读取当前会话的一条完整记忆。

        Args:
            id(string): 记忆 ID，例如 ent-... 或 pt-YYYYMMDD-...。
        """
        return await self.memory_open(event, id)

    # ---------- 管理命令：手动摘要 / 撤销合并 ----------

    @filter.command("memory_digest")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def memory_digest(self, event: AstrMessageEvent):
        """手动补跑摘要：/memory_digest [YYYY-MM-DD] [--force]"""
        try:
            self._ensure_service()
            if self.runner is None or self.scheduler is None:
                yield event.plain_result("每日摘要已在配置中关闭")
                return
            args = (event.message_str or "").split()
            day = self._parse_day_arg(args[1:]) if len(args) > 1 else None
            force = "--force" in args
            if day is None:
                day = local_day(datetime.now(timezone.utc), self.tz) - timedelta(days=1)
            results = await self.scheduler.run_day(day, force=force)
            if not results:
                yield event.plain_result(
                    f"{day.isoformat()} 没有需要处理的会话（无可读消息或已完成）"
                )
                return
            lines = [f"{day.isoformat()} 摘要结果："]
            for item in results:
                lines.append(
                    "{scope}：{status}，事实 {facts}，写入 {written}".format(
                        scope=item.get("scope", ""),
                        status=item.get("status", ""),
                        facts=item.get("facts", 0),
                        written=item.get("written", 0),
                    )
                )
            yield event.plain_result("\n".join(lines))
        except Exception as exc:  # noqa: BLE001
            logger.exception("memory_person: memory_digest 失败")
            yield event.plain_result(f"摘要执行失败：{exc}")

    @filter.command("memory_undo")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def memory_undo(self, event: AstrMessageEvent):
        """撤销最近一次合并/去重：/memory_undo（恢复最近一份备份）"""
        try:
            service = self._ensure_service()
            backups = await asyncio.to_thread(list_backups, service.store.root)
            if not backups:
                yield event.plain_result("没有可撤销的备份")
                return
            restored = await asyncio.to_thread(undo_latest, service.store)
            yield event.plain_result(
                "已恢复最近一份备份（{}）：{}".format(
                    backups[-1].name, "、".join(restored) or "没有 scope 被恢复"
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("memory_person: memory_undo 失败")
            yield event.plain_result(f"撤销失败：{exc}")

    @staticmethod
    def _parse_day_arg(args: list[str]) -> date | None:
        for value in args:
            if value.startswith("--"):
                continue
            try:
                return datetime.strptime(value, "%Y-%m-%d").date()
            except ValueError:
                continue
        return None

    # ---------- 提示词引导 + 可选每轮注入 ----------

    @filter.on_llm_request()
    async def inject_memory(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """默认只追加记忆引导语；``inject_count > 0`` 时才注入条目。"""
        settings = self.settings
        if settings is None or not settings.enabled:
            return
        scope = self._event_scope(event)
        if not scope or not self._scope_active(scope):
            return
        try:
            # 初始化失败时不要引导模型去调用会报错的工具。
            self._ensure_service()
        except Exception:  # noqa: BLE001 - 引导失败不能影响正常对话
            return
        try:
            self._append_guidance(req)
        except Exception:  # noqa: BLE001 - 引导失败不能影响正常对话
            logger.exception("memory_person: 记忆引导注入失败")

        count = int(getattr(settings, "inject_count", 0) or 0)
        if count <= 0:
            return
        try:
            service = self._ensure_service()
            query = str(getattr(event, "message_str", "") or "").strip()
            if query:
                entries = await asyncio.to_thread(
                    service.search_entries, scope, fit_query(query), count
                )
            else:
                entries = await asyncio.to_thread(
                    service.recent_entries, scope, count
                )
            text = render_injection(
                entries, int(getattr(settings, "inject_budget_chars", 800) or 0)
            )
        except Exception:  # noqa: BLE001 - 注入失败不能影响正常对话
            logger.exception("memory_person: 记忆注入失败")
            return
        if not text:
            return
        parts = getattr(req, "extra_user_content_parts", None)
        if isinstance(parts, list):
            parts.append(TextPart(text=text))
        else:
            req.system_prompt = f"{req.system_prompt or ''}\n{text}".strip()

    def _append_guidance(self, req: ProviderRequest) -> None:
        """把引导语追加到系统提示；重复处理同一请求时不重复追加。"""
        settings = self.settings
        if settings is None or not getattr(settings, "guidance_enabled", True):
            return
        system = getattr(req, "system_prompt", "") or ""
        if GUIDANCE_ANCHOR in system:
            return
        text = build_guidance(
            remember_enabled=bool(getattr(settings, "remember_enabled", False))
        )
        req.system_prompt = f"{system}\n\n{text}".strip() if system else text
