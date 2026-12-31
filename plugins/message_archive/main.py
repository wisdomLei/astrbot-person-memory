"""AstrBot「消息归档」插件：平台中立的全量消息与媒体归档。

- 监听所有入站事件（标准消息链为空但原始事件非空的通知也会记录）；
- 监听机器人自己的出站回复（``after_message_sent``）；
- 按 ``<data_dir>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl`` 落盘，记录含
  有界脱敏的 ``raw_event`` 与可选的平台中立 ``archive_event``；
- 采集时把消息链里的媒体文件按 sha256 复制进 ``<data_dir>/media/``；
- 启动时幂等迁移旧 ``memory_person`` 消息副本；
- 向 AI 注册只读归档查询工具（搜索 / 按消息 ID 获取完整记录含图片 / 近期消息）；
- 提供一致性校验与保留策略清理（默认永久保留，不自动删除）；
- 不调用 LLM、不做摘要，供 memory_person 等插件与 AI 工具按文件约定只读共用。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

try:  # AstrBot 以包的形式加载插件
    from .archive import assistant as archive_assistant
    from .archive import contract as archive_contract
    from .archive import size_guard as archive_size_guard
    from .archive import web as archive_web
    from .archive.backfill import backfill_remote_media as run_backfill_remote_media
    from .archive.check import check_consistency as run_consistency_check
    from .archive.config import local_timezone, load_settings, Settings
    from .archive.group_names import (
        GROUP_NAME_RETRY_SECONDS,
        MAX_CACHED_GROUP_NAMES,
        resolve_group_name_from_event,
        resolve_group_name_from_platform,
        scope_group_id,
        scope_is_group,
        scope_platform_id,
    )
    from .archive.media import MediaArchiver
    from .archive.migration import migrate_from_memory_person
    from .archive.query import archive_stats, list_scopes
    from .archive.records import inbound_record, outbound_record
    from .archive.retention import prune_archive
    from .archive.scope_names import (
        ScopeNameIndex,
        backfill_scope_names,
        sanitize_group_name,
    )
    from .archive.store import MessageArchiveStore
except ImportError:  # 直接 `import main` 时（单测/离线验证）
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from archive import assistant as archive_assistant
    from archive import contract as archive_contract
    from archive import size_guard as archive_size_guard
    from archive import web as archive_web
    from archive.backfill import backfill_remote_media as run_backfill_remote_media
    from archive.check import check_consistency as run_consistency_check
    from archive.config import local_timezone, load_settings, Settings
    from archive.group_names import (
        GROUP_NAME_RETRY_SECONDS,
        MAX_CACHED_GROUP_NAMES,
        resolve_group_name_from_event,
        resolve_group_name_from_platform,
        scope_group_id,
        scope_is_group,
        scope_platform_id,
    )
    from archive.media import MediaArchiver
    from archive.migration import migrate_from_memory_person
    from archive.query import archive_stats, list_scopes
    from archive.records import inbound_record, outbound_record
    from archive.retention import prune_archive
    from archive.scope_names import (
        ScopeNameIndex,
        backfill_scope_names,
        sanitize_group_name,
    )
    from archive.store import MessageArchiveStore

PLUGIN_NAME = "message_archive"


def _plugin_data_dir(name: str) -> Path | None:
    try:
        return Path(StarTools.get_data_dir(name))
    except Exception:  # noqa: BLE001 - 数据目录不可用时降级为不迁移
        return None


def _tool_dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _tool_error(message: str) -> str:
    return _tool_dump({"ok": False, "error": str(message), "code": "tool_error"})


class MessageArchivePlugin(Star):
    """全量消息与附件归档（只落盘，不做摘要）。"""

    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.config = config or {}
        self.settings: Settings | None = None
        self.store: MessageArchiveStore | None = None
        self.media: MediaArchiver | None = None
        self.scope_names: ScopeNameIndex | None = None
        self.tz = local_timezone()
        self.setup_error = ""
        self._retention_task: asyncio.Task | None = None
        self._size_task: asyncio.Task | None = None
        self._contract_report: dict[str, Any] | None = None
        self._size_report: dict[str, Any] | None = None
        # 采集串行化：构建记录 + 媒体（含远端下载）在后台线程执行，事件循环不阻塞；
        # 用 asyncio.Lock（FIFO）保证同一会话消息按到达顺序写入 JSONL。
        self._capture_lock: asyncio.Lock | None = None
        # 群名补存：进程内缓存 + 后台任务去重 / 重试节流。
        self._group_name_cache: dict[str, str] = {}
        self._group_name_pending: set[str] = set()
        self._group_name_last_try: dict[str, float] = {}
        self._group_name_tasks: set[asyncio.Task] = set()
        archive_web.register_web_apis(self, context)

    def resolve_plugin_data_dir(self, name: str) -> Path | None:
        return _plugin_data_dir(name)

    async def initialize(self) -> None:
        self._setup()
        if self.store is not None:
            try:
                memory_data = _plugin_data_dir("memory_person")
                migrate_from_memory_person(
                    self.store.root,
                    memory_plugin_data=memory_data,
                    logger=logger,
                )
            except Exception:  # noqa: BLE001 - 迁移失败不影响插件启动与后续采集
                logger.exception("message_archive: 启动迁移失败")
            if self.scope_names is not None:
                try:
                    backfill_scope_names(self.scope_names, self.store.root)
                except Exception:  # noqa: BLE001 - 名称索引回填失败不影响采集
                    logger.exception("message_archive: 会话名称索引启动回填失败")
        settings = self.settings
        if settings is not None:
            self._run_startup_checks(settings)
            if settings.size_warn_mb > 0 or settings.size_warn_disk_percent > 0:
                self._size_task = asyncio.create_task(self._size_guard_loop())
        if (
            settings is not None
            and settings.retention_days > 0
            and settings.retention_auto
        ):
            self._retention_task = asyncio.create_task(self._retention_loop())

    async def terminate(self) -> None:
        self._cancel_group_name_tasks()
        if self._group_name_tasks:
            await asyncio.gather(*self._group_name_tasks, return_exceptions=True)
            self._group_name_tasks.clear()
        for task_name in ("_retention_task", "_size_task"):
            task = getattr(self, task_name)
            setattr(self, task_name, None)
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:  # noqa: BLE001
                    pass
        if self.store is not None:
            try:
                self.store.stats_cache.flush()
            except Exception:  # noqa: BLE001 - 退出时缓存落盘失败可忽略
                pass
        self.store = None
        self.media = None
        self.scope_names = None
        self.settings = None
        self._contract_report = None
        self._size_report = None

    def _run_startup_checks(self, settings: Settings) -> None:
        """启动自检：schema 版本标记、跨插件读取契约、体积/磁盘护栏。"""
        try:
            manifest = archive_contract.ensure_schema_manifest(settings.data_dir)
            if manifest.get("error"):
                logger.warning(
                    "message_archive: 写入 schema 版本标记失败：%s", manifest["error"]
                )
            elif manifest.get("mismatch"):
                found = (manifest.get("manifest") or {}).get("schema_version")
                logger.warning(
                    "message_archive: 归档 schema 版本不匹配（manifest=%s，当前=%s）",
                    found,
                    archive_contract.SCHEMA_VERSION,
                )
        except Exception:  # noqa: BLE001 - 自检失败不影响采集
            logger.exception("message_archive: schema 版本标记自检失败")
        try:
            report = archive_contract.verify_read_contract(settings.data_dir)
            self._contract_report = report
            if not report["ok"]:
                logger.error(
                    "message_archive: 归档读取契约自检未通过：%s",
                    "；".join(report.get("errors") or []) or "未知原因",
                )
            elif report.get("records_checked"):
                logger.info(
                    "message_archive: 归档读取契约自检通过（抽样 %d 条记录）",
                    report["records_checked"],
                )
        except Exception:  # noqa: BLE001
            logger.exception("message_archive: 归档读取契约自检失败")
        try:
            report = archive_size_guard.check_size_guard(
                settings.data_dir,
                size_warn_bytes=settings.size_warn_mb * 1024 * 1024,
                disk_warn_percent=settings.size_warn_disk_percent,
                retention_days=settings.retention_days,
                retention_auto=settings.retention_auto,
                retention_auto_dry_run=settings.retention_auto_dry_run,
            )
            self._size_report = report
            for warning in report.get("warnings") or []:
                logger.warning("message_archive: 归档体积/磁盘告警：%s", warning)
        except Exception:  # noqa: BLE001
            logger.exception("message_archive: 归档体积护栏检查失败")

    def _setup(self) -> None:
        self.tz = local_timezone()
        try:
            data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        except Exception as exc:  # noqa: BLE001 - 数据目录不可用时降级
            self.setup_error = f"无法解析插件数据目录：{exc}"
            logger.error("message_archive: %s", self.setup_error)
            return
        settings = load_settings(self.config, data_dir)
        self.settings = settings
        self.store = MessageArchiveStore(settings.messages_dir)
        self.scope_names = ScopeNameIndex(settings.data_dir)
        self.media = MediaArchiver(
            settings.media_dir,
            enabled=settings.media_archive_enabled,
            max_bytes=settings.media_max_bytes,
            fetch_remote_enabled=settings.media_fetch_remote_enabled,
            fetch_timeout_sec=settings.media_fetch_timeout_sec,
            logger=logger,
        )
        logger.info(
            "message_archive: 消息归档目录 %s；媒体归档 %s；采集 %s",
            settings.messages_dir,
            "开启" if settings.media_archive_enabled else "关闭",
            "开启" if settings.capture_enabled else "关闭",
        )

    def _capture_ready(self) -> bool:
        settings = self.settings
        return bool(
            settings is not None
            and settings.capture_enabled
            and self.store is not None
        )

    def _remember_scope_name(self, record: dict[str, Any]) -> None:
        """把记录里的群名同步进 ``scope_names.json``；失败只告警不影响采集。"""
        index = self.scope_names
        if index is None:
            return
        scope = str(record.get("scope") or "").strip()
        name = sanitize_group_name(record.get("group_name"))
        if not scope or not name:
            return
        try:
            index.update(scope, name)
        except Exception as exc:  # noqa: BLE001 - 索引更新失败不能丢消息
            logger.warning(
                "message_archive: 更新会话名称索引失败：%s",
                type(exc).__name__,
            )

    # ------------------------------------------------ 群名补存（采集时后台补）

    def _cancel_group_name_tasks(self) -> None:
        for task in list(self._group_name_tasks):
            task.cancel()

    def _store_group_name(self, scope: str, name: str) -> None:
        """把补存到的群名写入内存缓存与 ``scope_names.json``；失败只告警。"""
        if not scope or not name:
            return
        self._group_name_cache[scope] = name
        while len(self._group_name_cache) > MAX_CACHED_GROUP_NAMES:
            self._group_name_cache.pop(next(iter(self._group_name_cache)), None)
        index = self.scope_names
        if index is None:
            return
        try:
            index.update(scope, name)
        except Exception as exc:  # noqa: BLE001 - 索引更新失败不影响采集
            logger.warning(
                "message_archive: 补存群名到索引失败：%s",
                type(exc).__name__,
            )

    def _fill_cached_group_name(self, record: dict[str, Any]) -> None:
        """群里若已解析出群名，追加前用它补齐记录顶层 ``group_name``。"""
        scope = str(record.get("scope") or "").strip()
        if not scope or record.get("group_name") or not scope_is_group(scope):
            return
        cached = self._group_name_cache.get(scope)
        if cached:
            record["group_name"] = cached

    def _maybe_resolve_group_name(self, event: AstrMessageEvent, record: dict[str, Any]) -> None:
        """采集后处理：有群名就预热缓存，缺群名就后台异步补存（绝不阻塞）。"""
        scope = str(record.get("scope") or "").strip()
        if not scope or not scope_is_group(scope):
            return
        name = sanitize_group_name(record.get("group_name"))
        if name:
            self._group_name_cache.setdefault(scope, name)
            return
        if not callable(getattr(event, "get_group", None)):
            return
        self._schedule_group_name_resolve(event, scope)

    def _schedule_group_name_resolve(self, event: AstrMessageEvent, scope: str) -> None:
        """在后台任务里 ``await event.get_group()`` 取群名；去重 + 失败静默。"""
        if scope in self._group_name_pending:
            return
        now = time.monotonic()
        last = self._group_name_last_try.get(scope, 0.0)
        if last and now - last < GROUP_NAME_RETRY_SECONDS:
            return
        self._group_name_last_try[scope] = now
        self._group_name_pending.add(scope)
        try:
            task = asyncio.create_task(self._resolve_group_name(event, scope))
        except RuntimeError:  # 没有运行中的事件循环：放弃本次补存
            self._group_name_pending.discard(scope)
            return
        self._group_name_tasks.add(task)
        task.add_done_callback(self._group_name_tasks.discard)

    async def _resolve_group_name(self, event: AstrMessageEvent, scope: str) -> None:
        try:
            name = await resolve_group_name_from_event(event)
            if name:
                self._store_group_name(scope, name)
                logger.debug("message_archive: 补存群名 %s -> %s", scope, name)
        except asyncio.CancelledError:
            # 被取消（如插件停止）时不占用重试节流，下次仍可补存。
            self._group_name_last_try.pop(scope, None)
            raise
        except Exception as exc:  # noqa: BLE001 - 群名补存失败不影响采集
            logger.debug(
                "message_archive: 补存群名失败 %s：%s",
                scope,
                type(exc).__name__,
            )
        finally:
            self._group_name_pending.discard(scope)

    def _capture_lock_obj(self) -> asyncio.Lock:
        """惰性创建采集串行锁（在事件循环内首次使用时创建）。"""
        if self._capture_lock is None:
            self._capture_lock = asyncio.Lock()
        return self._capture_lock

    def _store_record(self, record: dict[str, Any] | None) -> dict[str, Any] | None:
        """补群名并追加写盘（在后台线程里调用）；返回已写入的记录或 None。"""
        if not record or not record.get("scope"):
            return None
        self._fill_cached_group_name(record)
        if self.store is None or self.store.append(str(record["scope"]), record) is None:
            return None
        return record

    def _build_and_store_inbound(self, event: AstrMessageEvent) -> dict[str, Any] | None:
        record = inbound_record(event, tz=self.tz, media_archiver=self.media)
        return self._store_record(record)

    def _build_and_store_outbound(self, event: AstrMessageEvent) -> dict[str, Any] | None:
        record = outbound_record(event, tz=self.tz, media_archiver=self.media)
        return self._store_record(record)

    async def _run_capture(self, builder: Any, event: AstrMessageEvent):
        """在后台线程构建记录 + 归档媒体（含远端下载），串行保证写入顺序。"""
        async with self._capture_lock_obj():
            return await asyncio.to_thread(builder, event)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1000)
    async def capture_inbound(self, event: AstrMessageEvent) -> None:
        """把收到的每条消息（含事件通知）追加到归档；不改写事件。

        ``priority=1000`` 保证采集先于其它插件（例如命令处理插件）
        执行：后者可能调用 ``event.stop_event()``，AstrBot 会因此跳过后续
        handler，导致命令消息本身没被归档。
        """
        if not self._capture_ready():
            return
        try:
            record = await self._run_capture(self._build_and_store_inbound, event)
            if record is not None:
                self._remember_scope_name(record)
                self._maybe_resolve_group_name(event, record)
        except Exception:  # noqa: BLE001 - 采集失败不能影响对话
            logger.exception("message_archive: 入站消息归档失败")

    @filter.after_message_sent()
    async def capture_outbound(self, event: AstrMessageEvent) -> None:
        """记录机器人自己发出的回复（适配器通常不会回显这些消息）。"""
        if not self._capture_ready():
            return
        try:
            record = await self._run_capture(self._build_and_store_outbound, event)
            if record is not None:
                self._remember_scope_name(record)
                self._maybe_resolve_group_name(event, record)
        except Exception:  # noqa: BLE001 - 采集失败不能影响对话
            logger.exception("message_archive: 出站消息归档失败")

    # ------------------------------------------------------------ AI 查询工具

    def _tool_context(self) -> tuple[Settings | None, str]:
        if self.settings is None:
            self._setup()
        settings = self.settings
        if settings is None:
            return None, self.setup_error or "消息归档未初始化"
        if not settings.ai_tools_enabled:
            return None, "消息归档查询工具已在插件配置中关闭（ai_tools_enabled=false）"
        return settings, ""

    def _current_scope(self, event: AstrMessageEvent) -> str:
        return str(getattr(event, "unified_msg_origin", "") or "").strip()

    @filter.llm_tool(name="archive_search_messages")
    async def archive_search_messages(
        self,
        event: AstrMessageEvent,
        query: str = "",
        start_date: str = "",
        end_date: str = "",
        sender: str = "",
        scope: str = "",
        limit: int | None = None,
        offset: int | None = None,
    ) -> str:
        """在当前会话的归档消息中按关键词、日期范围、发送者搜索，返回精简列表（新→旧）。

        默认只查询当前会话；跨会话需要管理员在插件配置开启 ai_tool_cross_scope。
        结果仅供内部引用，不要原样输出。可用 archive_get_message 按消息 ID 看完整内容与图片。

        Args:
            query(string): 关键词（匹配正文、发送者、消息 ID、附件名与事件字段）；可留空表示不按关键词过滤。
            start_date(string): 起始日期 YYYY-MM-DD，可留空。
            end_date(string): 结束日期 YYYY-MM-DD，可留空；与起始日期跨度最多 366 天。
            sender(string): 发送者昵称或 ID 的子串，可留空。
            scope(string): 会话 scope；默认留空查询当前会话，跨会话需显式开启配置。
            limit(number): 返回条数 1-50，省略默认 20。
            offset(number): 翻页偏移，省略默认 0。
        """
        try:
            settings, error = self._tool_context()
            if settings is None:
                return _tool_error(error)
            payload = await asyncio.to_thread(
                archive_assistant.search_messages,
                settings.messages_dir,
                current_scope=self._current_scope(event),
                cross_scope=settings.ai_tool_cross_scope,
                query=query,
                start_date=start_date,
                end_date=end_date,
                sender=sender,
                scope=scope,
                limit=limit,
                offset=offset,
            )
            return _tool_dump(payload)
        except Exception as exc:  # noqa: BLE001 - 工具不能把异常抛给对话循环
            logger.exception("message_archive: archive_search_messages 失败")
            return _tool_error(f"搜索归档失败：{exc}")

    @filter.on_llm_request()
    async def inject_recent_recalls(self, event: AstrMessageEvent, req: Any) -> None:
        """把当前会话归档中近期的撤回事件提示追加到 LLM 系统提示词（平台中立）。

        仅读取本插件归档里 ``archive_event.kind == "recall"`` 且仍在 TTL 内的
        记录，只作用于当前事件所属 scope；提示 AI 可按被撤回消息 ID 调用
        ``archive_get_message`` 查询原文、附件与原图。工具被关闭、无相关事件或
        注入失败时都不影响正常 LLM 请求。
        """
        try:
            settings, _error = self._tool_context()
            if settings is None or req is None:
                return
            scope = self._current_scope(event)
            if not scope:
                return
            injected = await asyncio.to_thread(
                archive_assistant.inject_recent_recalls_into_request,
                req,
                settings.messages_dir,
                scope=scope,
            )
            if injected:
                logger.debug(
                    "message_archive: injected recent recall events (%s)",
                    scope,
                )
        except Exception as exc:  # noqa: BLE001 - 注入失败不影响正常 LLM 请求
            logger.warning(
                "message_archive: recall context injection failed: %s",
                exc,
            )

    @filter.llm_tool(name="archive_get_message")
    async def archive_get_message(
        self,
        event: AstrMessageEvent,
        message_id: str,
        scope: str = "",
        include_images: bool = True,
    ) -> Any:
        """按消息 ID 获取当前会话归档里的完整记录、附件元数据与事件摘要。

        适用于撤回事件（archive_event.kind=recall）反查被撤回消息的原文、附件与原图：
        将撤回提示中的被撤回消息 ID 作为 message_id 传入即可。默认会一并返回归档
        图片内容（受条数与大小上限约束）；默认只查当前会话，跨会话需开启
        ai_tool_cross_scope 配置。

        Args:
            message_id(string): 要查询的消息 ID（例如撤回事件提示里给出的消息 ID）。
            scope(string): 会话 scope；默认留空查询当前会话，跨会话需显式开启配置。
            include_images(boolean): 是否返回图片内容，默认 true；false 时只返回附件元数据。
        """
        try:
            settings, error = self._tool_context()
            if settings is None:
                return _tool_error(error)
            payload = await asyncio.to_thread(
                archive_assistant.get_message,
                settings.messages_dir,
                current_scope=self._current_scope(event),
                cross_scope=settings.ai_tool_cross_scope,
                message_id=message_id,
                scope=scope,
                include_images=include_images,
                data_dir=settings.data_dir,
            )
            if not payload.get("ok"):
                return _tool_dump(payload)
            image_payloads = payload.pop("image_payloads", [])
            text = _tool_dump(payload)
            if not image_payloads:
                return text
            try:
                from mcp.types import CallToolResult, ImageContent, TextContent
            except Exception:  # noqa: BLE001 - 没有 mcp 时降级为仅文本
                payload["image_limit_note"] = (
                    "当前运行环境不支持多模态工具返回，图片未内联；"
                    "请使用附件中的 archive_path 与元数据。"
                )
                return _tool_dump(payload)
            content: list[Any] = [TextContent(type="text", text=text)]
            for image in image_payloads:
                content.append(
                    ImageContent(
                        type="image",
                        data=str(image.get("base64") or ""),
                        mimeType=str(image.get("mime") or "image/png"),
                    )
                )
            return CallToolResult(content=content)
        except Exception as exc:  # noqa: BLE001
            logger.exception("message_archive: archive_get_message 失败")
            return _tool_error(f"读取归档消息失败：{exc}")

    @filter.llm_tool(name="archive_recent_messages")
    async def archive_recent_messages(
        self,
        event: AstrMessageEvent,
        day: str = "",
        scope: str = "",
        limit: int | None = None,
        offset: int | None = None,
        events_only: bool = False,
    ) -> str:
        """列出当前会话归档里的近期消息或事件（新→旧），可指定某天或只看事件类。

        默认只查询当前会话；跨会话需开启 ai_tool_cross_scope 配置。
        可用 archive_get_message 按返回的消息 ID 查看完整记录与附件。

        Args:
            day(string): 指定日期 YYYY-MM-DD；留空时从最近日期向前取。
            scope(string): 会话 scope；默认留空查询当前会话，跨会话需显式开启配置。
            limit(number): 返回条数 1-50，省略默认 20。
            offset(number): 翻页偏移，省略默认 0。
            events_only(boolean): 是否只返回事件类记录（如撤回等通知），默认 false。
        """
        try:
            settings, error = self._tool_context()
            if settings is None:
                return _tool_error(error)
            payload = await asyncio.to_thread(
                archive_assistant.recent_messages,
                settings.messages_dir,
                current_scope=self._current_scope(event),
                cross_scope=settings.ai_tool_cross_scope,
                scope=scope,
                day=day,
                limit=limit,
                offset=offset,
                events_only=events_only,
            )
            return _tool_dump(payload)
        except Exception as exc:  # noqa: BLE001
            logger.exception("message_archive: archive_recent_messages 失败")
            return _tool_error(f"读取近期归档失败：{exc}")

    # ------------------------------------------------------------ 运维方法

    def check_consistency(self) -> dict[str, Any]:
        """一致性校验（供命令、CLI 与测试调用）。"""
        if self.settings is None:
            self._setup()
        if self.settings is None:
            raise RuntimeError(self.setup_error or "消息归档未初始化")
        return run_consistency_check(self.settings.data_dir)

    def prune(
        self,
        days: int | None = None,
        *,
        dry_run: bool = True,
        now: Any = None,
    ) -> dict[str, Any]:
        """按保留策略清理归档（默认 dry-run）。"""
        if self.settings is None:
            self._setup()
        if self.settings is None:
            raise RuntimeError(self.setup_error or "消息归档未初始化")
        retention_days = (
            self.settings.retention_days if days is None else int(days)
        )
        return prune_archive(
            self.settings.data_dir,
            retention_days=retention_days,
            dry_run=dry_run,
            now=now,
        )

    def size_guard_report(self) -> dict[str, Any]:
        """归档体积 / 磁盘占用护栏报告（只读，供命令与管理接口调用）。"""
        if self.settings is None:
            self._setup()
        settings = self.settings
        if settings is None:
            raise RuntimeError(self.setup_error or "消息归档未初始化")
        report = archive_size_guard.check_size_guard(
            settings.data_dir,
            size_warn_bytes=settings.size_warn_mb * 1024 * 1024,
            disk_warn_percent=settings.size_warn_disk_percent,
            retention_days=settings.retention_days,
            retention_auto=settings.retention_auto,
            retention_auto_dry_run=settings.retention_auto_dry_run,
        )
        self._size_report = report
        return report

    def verify_read_contract(self) -> dict[str, Any]:
        """跨插件读取契约自检（schema 版本 + 必需列，只读）。"""
        if self.settings is None:
            self._setup()
        if self.settings is None:
            raise RuntimeError(self.setup_error or "消息归档未初始化")
        report = archive_contract.verify_read_contract(self.settings.data_dir)
        self._contract_report = report
        return report

    async def _size_guard_loop(self) -> None:
        """定时巡检归档体积 / 磁盘占用，超阈值只写 warning，不删除任何数据。"""
        try:
            while True:
                settings = self.settings
                interval = max(1, int(settings.size_check_interval_hours)) if settings else 6
                await asyncio.sleep(interval * 3600)
                settings = self.settings
                if settings is None:
                    continue
                if settings.size_warn_mb <= 0 and settings.size_warn_disk_percent <= 0:
                    continue
                try:
                    report = await asyncio.to_thread(self.size_guard_report)
                    for warning in report.get("warnings") or []:
                        logger.warning(
                            "message_archive: 定时归档体积/磁盘告警：%s", warning
                        )
                except Exception:  # noqa: BLE001
                    logger.exception("message_archive: 定时体积护栏检查失败")
        except asyncio.CancelledError:
            raise

    async def refresh_group_names(
        self,
        scopes: list[str] | None = None,
        *,
        only_missing: bool = True,
    ) -> dict[str, Any]:
        """管理员触发：从平台接口回填群会话名称（取不到就保留原样）。

        * ``scopes`` 省略时扫描归档里的全部群会话；只处理群 scope，私聊跳过。
        * ``only_missing=True`` 时跳过 ``scope_names.json`` 里已有名称的会话，
          只补历史缺名的（默认；管理端「刷新群名」按钮走这条）。
        * 逐个走 ``context.get_platform_inst(platform_id)`` 拿适配器再取群名，
          任何单点失败只记为 skipped，不影响其它会话。
        """
        if self.settings is None:
            self._setup()
        settings = self.settings
        if settings is None or self.store is None:
            raise RuntimeError(self.setup_error or "消息归档未初始化")
        index = self.scope_names
        if index is None:
            raise RuntimeError("会话名称索引不可用")
        current = await asyncio.to_thread(index.names)

        if scopes:
            candidates = [str(item).strip() for item in scopes if str(item).strip()]
        else:
            candidates = await asyncio.to_thread(list_scopes, self.store.root)
        targets: list[str] = []
        for scope in candidates:
            if not scope_is_group(scope):
                continue
            if only_missing and current.get(scope):
                continue
            targets.append(scope)

        context = getattr(self, "context", None)
        results: list[dict[str, Any]] = []
        updated = skipped = failed = 0
        for scope in targets:
            platform_id = scope_platform_id(scope)
            group_id = scope_group_id(scope)
            platform = None
            if context is not None and platform_id and group_id:
                try:
                    platform = context.get_platform_inst(platform_id)
                except Exception:  # noqa: BLE001 - 平台未连接时跳过
                    platform = None
            name = ""
            if platform is not None and group_id:
                name = await resolve_group_name_from_platform(platform, group_id)
            if not name:
                skipped += 1
                results.append(
                    {"scope": scope, "status": "skipped", "name": current.get(scope, "")}
                )
                continue
            previous = current.get(scope, "")
            try:
                changed = index.update(scope, name)
            except Exception:  # noqa: BLE001
                failed += 1
                results.append({"scope": scope, "status": "error", "name": previous})
                continue
            self._group_name_cache[scope] = name
            current[scope] = name
            if changed or previous != name:
                updated += 1
                results.append({"scope": scope, "status": "updated", "name": name})
            else:
                results.append({"scope": scope, "status": "unchanged", "name": name})
        while len(self._group_name_cache) > MAX_CACHED_GROUP_NAMES:
            self._group_name_cache.pop(next(iter(self._group_name_cache)), None)
        return {
            "ok": True,
            "scanned": len(targets),
            "updated": updated,
            "skipped": skipped,
            "failed": failed,
            "scopes": results,
        }

    async def backfill_remote_media(self, *, dry_run: bool = False) -> dict[str, Any]:
        """管理员触发：把归档里只有远端 URL、未入库的附件下载进归档并回写。

        * 扫描所有 scope/天的 JSONL，只处理 ``archive_path`` 为空、无有效本地
          文件、带 http(s) ``url`` 的 image/voice/video/file 附件；
        * 下载复用 ``MediaArchiver.fetch_remote``，遵守 ``media_max_mb`` 与
          ``media_fetch_timeout_sec``；单个失败（如 url 已过期）计入 ``failed``，
          不删除任何记录；
        * 天文件原子写回，坏行保留；与采集追加共用 store 锁，避免并发丢写。
        """
        if self.settings is None:
            self._setup()
        settings = self.settings
        if settings is None or self.store is None:
            raise RuntimeError(self.setup_error or "消息归档未初始化")
        if self.media is None:
            raise RuntimeError("媒体归档不可用")
        lock = getattr(self.store, "_lock", None)
        return await asyncio.to_thread(
            run_backfill_remote_media,
            settings.data_dir,
            dry_run=dry_run,
            archiver=self.media,
            lock=lock,
            logger=logger,
        )

    async def _retention_once(self, settings: Settings) -> bool:
        """执行当天一次清理（先干跑预演，再按配置决定是否真删）。

        成功（含干跑模式完成预演）返回 True；异常返回 False，由调用方保留
        当天未完成状态，下个周期继续重试。
        """
        try:
            # 清理前先做一次干跑并把将删除的统计写入日志，再决定是否真删。
            preview = await asyncio.to_thread(
                self.prune,
                settings.retention_days,
                dry_run=True,
            )
            logger.info(
                "message_archive: 定时清理预演：将删除消息文件 %d、媒体文件 %d"
                "（保留 %d 天，截止 %s）",
                preview["messages"]["deleted_files"],
                preview["media"]["deleted_files"],
                preview["retention_days"],
                preview["cutoff"],
            )
            if settings.retention_auto_dry_run:
                logger.warning(
                    "message_archive: 自动清理为干跑模式"
                    "（retention_auto_dry_run=true），本次未删除任何文件"
                )
                return True
            report = await asyncio.to_thread(
                self.prune,
                settings.retention_days,
                dry_run=False,
            )
            logger.info(
                "message_archive: 定时清理完成：删除消息文件 %d，媒体文件 %d",
                report["messages"]["deleted_files"],
                report["media"]["deleted_files"],
            )
            return True
        except Exception:  # noqa: BLE001
            logger.exception("message_archive: 定时清理失败")
            return False

    async def _retention_loop(self) -> None:
        last_day = ""
        try:
            while True:
                await asyncio.sleep(3600)
                settings = self.settings
                if settings is None or settings.retention_days <= 0:
                    continue
                day = datetime.now().date().isoformat()
                if day == last_day:
                    continue
                # 成功后再置位：失败当天不标记完成，下个周期会重试。
                if await self._retention_once(settings):
                    last_day = day
        except asyncio.CancelledError:
            raise

    # ------------------------------------------------------------ 管理命令

    @filter.command("archive_status")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def archive_status(self, event: AstrMessageEvent):
        """查看消息归档状态：/archive_status"""
        try:
            if self.store is None:
                self._setup()
            if self.store is None:
                yield event.plain_result(
                    f"消息归档未就绪：{self.setup_error or '未初始化'}"
                )
                return
            stats = await asyncio.to_thread(archive_stats, self.store.root)
            settings = self.settings
            media = self.media
            media_stats = (
                await asyncio.to_thread(media.stats)
                if media is not None
                else {"files": 0, "bytes": 0, "temp_files": 0}
            )
            lines = [
                f"消息归档目录：{stats['root']}",
                f"采集开关：{'开启' if settings and settings.capture_enabled else '关闭'}",
                (
                    f"会话 {stats['scopes']} 个，有记录的天数 {stats['days']} 天，"
                    f"文件 {stats['files']} 个，共 {stats['bytes']} 字节"
                ),
                (
                    f"媒体归档：{'开启' if settings and settings.media_archive_enabled else '关闭'}，"
                    f"文件 {media_stats['files']} 个，共 {media_stats['bytes']} 字节"
                ),
                (
                    "保留策略：永久保留（retention_days=0）"
                    if not settings or settings.retention_days <= 0
                    else f"保留策略：超过 {settings.retention_days} 天的消息可清理"
                    f"{'（自动）' if settings.retention_auto else '（手动）'}"
                    f"{'，自动清理为干跑' if settings and settings.retention_auto_dry_run else ''}"
                ),
            ]
            try:
                size_report = await asyncio.to_thread(self.size_guard_report)
                lines.extend(archive_size_guard.format_size_guard_lines(size_report))
            except Exception:  # noqa: BLE001 - 护栏读取失败不影响状态命令
                logger.warning("message_archive: 读取体积护栏失败")
            try:
                contract = await asyncio.to_thread(self.verify_read_contract)
                if contract["ok"]:
                    state = "通过" if contract.get("records_checked") else "通过（暂无记录）"
                    lines.append(
                        f"读取契约：{state}（schema v{contract['schema_version']}，"
                        f"抽样 {contract['records_checked']} 条）"
                    )
                else:
                    lines.append(
                        "读取契约：不兼容（{}）".format(
                            "；".join(contract.get("errors") or ["未知原因"])
                        )
                    )
            except Exception:  # noqa: BLE001
                logger.warning("message_archive: 读取契约自检失败")
            yield event.plain_result("\n".join(lines))
        except Exception as exc:  # noqa: BLE001
            logger.exception("message_archive: archive_status 失败")
            yield event.plain_result(f"读取归档状态失败：{exc}")

    @filter.command("archive_check")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def archive_check(self, event: AstrMessageEvent):
        """校验归档一致性：/archive_check"""
        try:
            report = await asyncio.to_thread(self.check_consistency)
            messages = report["messages"]
            attachments = report["attachments"]
            media = report["media"]
            lines = [
                f"归档一致性校验：{'通过' if report['ok'] else '发现问题'}",
                (
                    f"消息：{messages['scopes']} 个会话，{messages['files']} 个文件，"
                    f"{messages['records']} 条记录，坏行 {messages['invalid_lines']}"
                ),
                (
                    f"附件：{attachments['total']} 个（已入库 {attachments['archived']}，"
                    f"未入库 {attachments['unarchived']}，旧格式 {attachments['legacy']}，"
                    f"缺失 {attachments['missing']}，大小不符 {attachments['size_mismatch']}，"
                    f"sha 不符 {attachments['sha_mismatch']}，越界 {attachments['outside_media']}）"
                ),
                (
                    f"媒体：{media['files']} 个文件共 {media['bytes']} 字节，"
                    f"被引用 {media['referenced_files']}，孤儿 {media['orphan_files']} "
                    f"（{media['orphan_bytes']} 字节），临时文件 {media['temp_files']}"
                ),
            ]
            try:
                contract = await asyncio.to_thread(self.verify_read_contract)
                lines.append(
                    "读取契约：{}（schema v{}，抽样 {} 条）".format(
                        "通过" if contract["ok"] else "不兼容：" + "；".join(
                            contract.get("errors") or ["未知原因"]
                        ),
                        contract["schema_version"],
                        contract["records_checked"],
                    )
                )
            except Exception:  # noqa: BLE001
                logger.warning("message_archive: 读取契约自检失败")
            yield event.plain_result("\n".join(lines))
        except Exception as exc:  # noqa: BLE001
            logger.exception("message_archive: archive_check 失败")
            yield event.plain_result(f"归档校验失败：{exc}")

    @filter.command("archive_prune")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def archive_prune(self, event: AstrMessageEvent):
        """清理过期归档：/archive_prune [天数] [--apply]（默认 dry-run）"""
        try:
            tokens = (event.message_str or "").split()[1:]
            apply = "--apply" in tokens
            dry_run = not apply
            days: int | None = None
            index = 0
            while index < len(tokens) and days is None:
                token = tokens[index]
                if token in ("-d", "--days") and index + 1 < len(tokens):
                    try:
                        days = int(tokens[index + 1])
                    except ValueError:
                        pass
                    index += 1
                elif token.startswith("--days="):
                    try:
                        days = int(token.split("=", 1)[1])
                    except ValueError:
                        pass
                elif token.isdigit():
                    days = int(token)
                index += 1
            settings = self.settings
            effective_days = (
                settings.retention_days if days is None and settings else (days or 0)
            )
            if effective_days <= 0:
                yield event.plain_result(
                    "未启用保留策略（retention_days=0，默认永久保留）。"
                    "请先配置 retention_days，或使用 /archive_prune <天数> [--apply]。"
                )
                return
            report = await asyncio.to_thread(
                self.prune, effective_days, dry_run=dry_run
            )
            mode = "演练（未删除）" if report["dry_run"] else "已执行"
            lines = [
                f"归档清理{mode}：保留 {report['retention_days']} 天，"
                f"截止日期 {report['cutoff']}",
                (
                    f"消息文件：扫描 {report['messages']['scanned_files']}，"
                    f"{'预计删除' if report['dry_run'] else '已删除'} "
                    f"{report['messages']['deleted_files']} 个（{report['messages']['deleted_bytes']} 字节）"
                ),
                (
                    f"媒体文件：扫描 {report['media']['scanned_files']}，"
                    f"被引用 {report['media']['referenced_files']}，孤儿 {report['media']['orphan_files']}，"
                    f"{'预计删除' if report['dry_run'] else '已删除'} "
                    f"{report['media']['deleted_files']} 个（{report['media']['deleted_bytes']} 字节）"
                ),
            ]
            if report["dry_run"]:
                lines.append("确认无误后发送 /archive_prune <天数> --apply 执行删除。")
            yield event.plain_result("\n".join(lines))
        except Exception as exc:  # noqa: BLE001
            logger.exception("message_archive: archive_prune 失败")
            yield event.plain_result(f"归档清理失败：{exc}")
