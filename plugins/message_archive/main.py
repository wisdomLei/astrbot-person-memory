"""AstrBot「消息归档」插件：全量消息、媒体文件与转发索引归档。

- 监听所有入站消息（含非唤醒的群消息、撤回等 golem_event）；
- 监听机器人自己的出站回复（``after_message_sent``）；
- 按 ``<data_dir>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl`` 落盘；
- 采集时把消息链里的媒体文件按 sha256 复制进 ``<data_dir>/media/``；
- 启动时幂等迁移旧 ``memory_person`` 消息副本与 ``wechat_golem`` 转发索引；
- 提供一致性校验与保留策略清理（默认永久保留，不自动删除）；
- 不调用 LLM、不做摘要，供 memory_person 等插件共用。
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

try:  # AstrBot 以包的形式加载插件
    from .archive import web as archive_web
    from .archive.check import check_consistency as run_consistency_check
    from .archive.config import local_timezone, load_settings, Settings
    from .archive.forward_records import migrate_forward_records
    from .archive.media import MediaArchiver
    from .archive.migration import migrate_from_memory_person
    from .archive.query import archive_stats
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
    from archive import web as archive_web
    from archive.check import check_consistency as run_consistency_check
    from archive.config import local_timezone, load_settings, Settings
    from archive.forward_records import migrate_forward_records
    from archive.media import MediaArchiver
    from archive.migration import migrate_from_memory_person
    from archive.query import archive_stats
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


def _forward_records_stats(root: Path) -> dict[str, int]:
    files = 0
    total_bytes = 0
    if root.is_dir():
        try:
            for path in root.glob("*.json"):
                if path.is_file():
                    files += 1
                    total_bytes += path.stat().st_size
        except OSError:
            pass
    return {"files": files, "bytes": total_bytes}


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
            try:
                wechat_data = _plugin_data_dir("wechat_golem")
                if self.settings is not None:
                    migrate_forward_records(
                        self.settings.forward_records_dir,
                        wechat_plugin_data=wechat_data,
                        logger=logger,
                    )
            except Exception:  # noqa: BLE001 - 转发索引迁移失败不影响启动
                logger.exception("message_archive: 转发索引启动迁移失败")
            if self.scope_names is not None:
                try:
                    backfill_scope_names(self.scope_names, self.store.root)
                except Exception:  # noqa: BLE001 - 名称索引回填失败不影响采集
                    logger.exception("message_archive: 会话名称索引启动回填失败")
        settings = self.settings
        if (
            settings is not None
            and settings.retention_days > 0
            and settings.retention_auto
        ):
            self._retention_task = asyncio.create_task(self._retention_loop())

    async def terminate(self) -> None:
        task = self._retention_task
        self._retention_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                pass
        self.store = None
        self.media = None
        self.scope_names = None
        self.settings = None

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

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def capture_inbound(self, event: AstrMessageEvent) -> None:
        """把收到的每条消息（含事件通知）追加到归档；不改写事件。"""
        if not self._capture_ready():
            return
        try:
            record = inbound_record(
                event, tz=self.tz, media_archiver=self.media
            )
            if record and record.get("scope"):
                if self.store.append(str(record["scope"]), record) is not None:
                    self._remember_scope_name(record)
        except Exception:  # noqa: BLE001 - 采集失败不能影响对话
            logger.exception("message_archive: 入站消息归档失败")

    @filter.after_message_sent()
    async def capture_outbound(self, event: AstrMessageEvent) -> None:
        """记录机器人自己发出的回复（适配器通常不会回显这些消息）。"""
        if not self._capture_ready():
            return
        try:
            record = outbound_record(
                event, tz=self.tz, media_archiver=self.media
            )
            if record and record.get("scope"):
                if self.store.append(str(record["scope"]), record) is not None:
                    self._remember_scope_name(record)
        except Exception:  # noqa: BLE001 - 采集失败不能影响对话
            logger.exception("message_archive: 出站消息归档失败")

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
                last_day = day
                try:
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
                except Exception:  # noqa: BLE001
                    logger.exception("message_archive: 定时清理失败")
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
            stats = archive_stats(self.store.root)
            settings = self.settings
            media_stats = (
                self.media.stats()
                if self.media is not None
                else {"files": 0, "bytes": 0, "temp_files": 0}
            )
            forward_stats = _forward_records_stats(
                settings.forward_records_dir if settings else self.store.root.parent / "forward_records"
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
                f"转发索引：文件 {forward_stats['files']} 个，共 {forward_stats['bytes']} 字节",
                (
                    "保留策略：永久保留（retention_days=0）"
                    if not settings or settings.retention_days <= 0
                    else f"保留策略：超过 {settings.retention_days} 天的消息可清理"
                    f"{'（自动）' if settings.retention_auto else '（手动）'}"
                ),
            ]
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
