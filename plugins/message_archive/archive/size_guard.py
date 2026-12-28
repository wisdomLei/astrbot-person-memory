"""归档体积 / 磁盘占用护栏（只读检查，不删除任何内容）。

默认永久保留（``retention_days=0``）意味着归档可能无限增长。为及早发现
隐私与磁盘风险，本模块在启动/定时巡检时统计 ``messages/`` 与 ``media/``
体积、以及归档所在磁盘的已用比例，超过可配置阈值即返回 warning 摘要
（由调用方写日志、在管理接口展示），**不会自动删除任何用户数据**。

真正的删除仍由显式保留策略（``retention.py``，默认 dry-run）负责。
"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_SIZE_WARN_MB = 2048  # 2 GiB
DEFAULT_DISK_WARN_PERCENT = 80


def _human_size(value: Any) -> str:
    try:
        size = float(value)
    except (TypeError, ValueError):
        size = 0.0
    if size < 1024:
        return f"{int(size)} B"
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        size /= 1024.0
        if size < 1024 or unit == "PB":
            return f"{size:.1f} {unit}"
    return f"{size:.1f} PB"


def _dir_bytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    try:
        for item in path.rglob("*"):
            try:
                if item.is_file():
                    total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def _existing_ancestor(path: Path) -> Path:
    """找到离 ``path`` 最近、真实存在的祖先目录（用于磁盘用量查询）。"""
    current = path
    while not current.exists():
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current


def check_size_guard(
    data_root: str | Path,
    *,
    size_warn_bytes: int = DEFAULT_SIZE_WARN_MB * 1024 * 1024,
    disk_warn_percent: int = DEFAULT_DISK_WARN_PERCENT,
    retention_days: int = 0,
    retention_auto: bool = False,
    retention_auto_dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """统计归档体积与磁盘占用，返回护栏报告（``ok`` 表示未超阈值）。

    只读：不创建、不修改、不删除任何文件。``size_warn_bytes<=0`` 关闭体积阈值，
    ``disk_warn_percent<=0`` 关闭磁盘阈值；任一阈值超限即写入 ``warnings``。
    """
    root = Path(data_root)
    messages_bytes = _dir_bytes(root / "messages")
    media_bytes = _dir_bytes(root / "media")
    total_bytes = messages_bytes + media_bytes

    try:
        threshold_bytes = max(0, int(size_warn_bytes))
    except (TypeError, ValueError):
        threshold_bytes = 0
    try:
        threshold_percent = max(0, min(int(disk_warn_percent), 100))
    except (TypeError, ValueError):
        threshold_percent = 0

    size_enabled = threshold_bytes > 0
    size_exceeded = bool(size_enabled and total_bytes > threshold_bytes)

    disk_total = 0
    disk_used = 0
    disk_free = 0
    disk_percent = 0.0
    disk_enabled = threshold_percent > 0
    disk_exceeded = False
    disk_error = ""
    if disk_enabled:
        try:
            usage = shutil.disk_usage(str(_existing_ancestor(root)))
            disk_total = int(usage.total)
            disk_used = int(usage.used)
            disk_free = int(usage.free)
            if disk_total > 0:
                disk_percent = round(disk_used / disk_total * 100.0, 1)
                disk_exceeded = disk_percent >= threshold_percent
        except OSError as exc:  # 无法读取磁盘用量时不误报，只记录错误
            disk_error = str(exc)

    warnings: list[str] = []
    if size_exceeded:
        warnings.append(
            "归档总大小 {total} 已超过阈值 {limit}（size_warn_mb≈{mb}）".format(
                total=_human_size(total_bytes),
                limit=_human_size(threshold_bytes),
                mb=int(threshold_bytes // (1024 * 1024)),
            )
        )
    if disk_exceeded:
        warnings.append(
            "归档所在磁盘已用 {percent}%（阈值 {limit}%），剩余 {free}".format(
                percent=f"{disk_percent:.1f}",
                limit=threshold_percent,
                free=_human_size(disk_free),
            )
        )

    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.astimezone()

    return {
        "checked_at": moment.isoformat(timespec="seconds"),
        "root": str(root),
        "ok": not warnings,
        "exceeded": bool(size_exceeded or disk_exceeded),
        "warnings": warnings,
        "messages": {"bytes": messages_bytes, "human": _human_size(messages_bytes)},
        "media": {"bytes": media_bytes, "human": _human_size(media_bytes)},
        "total": {"bytes": total_bytes, "human": _human_size(total_bytes)},
        "size": {
            "enabled": size_enabled,
            "warn_bytes": threshold_bytes,
            "warn_human": _human_size(threshold_bytes),
            "exceeded": size_exceeded,
        },
        "disk": {
            "enabled": disk_enabled,
            "total_bytes": disk_total,
            "used_bytes": disk_used,
            "free_bytes": disk_free,
            "used_percent": disk_percent,
            "warn_percent": threshold_percent,
            "exceeded": disk_exceeded,
            "error": disk_error,
        },
        "retention": {
            "retention_days": max(0, int(retention_days or 0)),
            "auto": bool(retention_auto),
            "auto_dry_run": bool(retention_auto_dry_run),
        },
    }


def format_size_guard_lines(report: dict[str, Any]) -> list[str]:
    """把护栏报告格式化成适合命令输出的若干行。"""
    total = report.get("total", {})
    disk = report.get("disk", {})
    size = report.get("size", {})
    lines = [
        "归档体积：{total}（messages {messages} + media {media}）".format(
            total=total.get("human", "-"),
            messages=report.get("messages", {}).get("human", "-"),
            media=report.get("media", {}).get("human", "-"),
        )
    ]
    if size.get("enabled"):
        lines.append(
            "体积阈值：{limit}{state}".format(
                limit=size.get("warn_human", "-"),
                state="（已超过）" if size.get("exceeded") else "（正常）",
            )
        )
    else:
        lines.append("体积阈值：已关闭（size_warn_mb=0）")
    if disk.get("enabled"):
        if disk.get("error"):
            lines.append(f"磁盘用量：读取失败（{disk.get('error')}）")
        else:
            lines.append(
                "磁盘用量：已用 {percent}%（阈值 {limit}%{state}），剩余 {free}".format(
                    percent=f"{disk.get('used_percent', 0):.1f}",
                    limit=disk.get("warn_percent", 0),
                    state="，已超过" if disk.get("exceeded") else "",
                    free=_human_size(disk.get("free_bytes", 0)),
                )
            )
    else:
        lines.append("磁盘阈值：已关闭（size_warn_disk_percent=0）")
    if report.get("warnings"):
        lines.append("⚠ " + "；".join(report["warnings"]))
    return lines


__all__ = [
    "DEFAULT_SIZE_WARN_MB",
    "DEFAULT_DISK_WARN_PERCENT",
    "check_size_guard",
    "format_size_guard_lines",
]
