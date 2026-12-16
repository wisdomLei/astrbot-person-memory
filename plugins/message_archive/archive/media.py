"""归档媒体文件：按内容 sha256 去重复制进归档私有目录。

目录布局::

    <data_root>/media/<sha256 前两位>/<sha256><ext>

约束：

* 只读取本地已落盘文件（组件的 ``path`` / ``file``）；拿不到本地文件或
  复制失败只记日志，绝不抛出，避免影响消息采集；
* 同内容去重（内容寻址）；先写同目录临时文件，``fsync`` 后原子落位；
* 单文件大小上限可配置（``media_max_mb``，默认 50 MiB）；
* 每条附件补齐约定字段 ``archive_path`` / ``archive_sha256`` / ``archive_size``
  （未入库时为空串 / 空串 / 0），旧记录没有这些字段由读取方按未入库处理。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

LOGGER = logging.getLogger("message_archive.media")

DEFAULT_MAX_MEDIA_BYTES = 50 * 1024 * 1024
_CHUNK_SIZE = 1024 * 1024
_SAFE_EXT = re.compile(r"^\.[a-z0-9]{1,10}$")
_ARCHIVED_KINDS = frozenset({"image", "voice", "video", "file"})


def _local_path_from_file(value: Any) -> str:
    """把组件 ``file`` 字段（file:// URI 或本地路径）转成路径。"""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text:
        return ""
    if text.lower().startswith("file://"):
        try:
            parsed = urlparse(text)
        except ValueError:
            return ""
        raw = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc not in ("", "localhost"):
            raw = f"//{parsed.netloc}{raw}"
        if os.name == "nt" and raw.startswith("/") and len(raw) > 2 and raw[2] == ":":
            raw = raw[1:]
        try:
            return os.path.abspath(raw)
        except OSError:
            return ""
    if "://" in text or text.lower().startswith(("base64:", "data:")):
        return ""
    try:
        return os.path.abspath(text)
    except OSError:
        return ""


def attachment_source_path(attachment: dict[str, Any]) -> str:
    """从附件条目里取可读的本地源文件路径（``path`` 优先，其次 ``file``）。"""
    path = str(attachment.get("path") or "").strip()
    if path:
        return path
    return _local_path_from_file(attachment.get("file"))


def _safe_extension(path: str) -> str:
    suffix = Path(path).suffix.lower()
    if suffix and _SAFE_EXT.match(suffix) and len(suffix) <= 11:
        return suffix
    return ""


class MediaArchiver:
    """把附件复制进 ``<media_root>/<sha前两位>/<sha><ext>``，同内容去重。"""

    def __init__(
        self,
        media_root: str | Path,
        *,
        enabled: bool = True,
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
        logger: logging.Logger | None = None,
    ) -> None:
        self.root = Path(media_root)
        self.enabled = bool(enabled)
        self.max_bytes = max(0, int(max_bytes))
        self._log = logger or LOGGER
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 单条入库

    def archive_file(self, source: str | Path) -> dict[str, Any]:
        """复制一个本地文件；返回 ``archive_path/archive_sha256/archive_size``。"""
        result = {"archive_path": "", "archive_sha256": "", "archive_size": 0}
        if not self.enabled:
            return result
        try:
            source_path = Path(source)
            if not source_path.is_file():
                self._log.warning("message_archive: 媒体文件不存在，跳过入库：%s", source)
                return result
            size = int(source_path.stat().st_size)
            if self.max_bytes > 0 and size > self.max_bytes:
                self._log.warning(
                    "message_archive: 媒体文件超过大小上限（%d > %d 字节），跳过入库：%s",
                    size,
                    self.max_bytes,
                    source,
                )
                return result

            self.root.mkdir(parents=True, exist_ok=True)
            handle, temp_name = tempfile.mkstemp(
                prefix=".media-", suffix=".tmp", dir=str(self.root)
            )
            temp_path = Path(temp_name)
            try:
                digest = hashlib.sha256()
                written = 0
                with os.fdopen(handle, "wb") as destination:
                    with source_path.open("rb") as origin:
                        while True:
                            chunk = origin.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            written += len(chunk)
                            if self.max_bytes > 0 and written > self.max_bytes:
                                raise ValueError(
                                    f"媒体文件读取时超过大小上限（{self.max_bytes} 字节）"
                                )
                            digest.update(chunk)
                            destination.write(chunk)
                    destination.flush()
                    try:
                        os.fsync(destination.fileno())
                    except OSError:
                        pass

                sha = digest.hexdigest()
                extension = _safe_extension(str(source_path))
                target_dir = self.root / sha[:2]
                with self._lock:
                    target_dir.mkdir(parents=True, exist_ok=True)
                    # 同内容去重：扩展名可能不同（同一图片 .png/.jpg 等），
                    # 只要已有同 sha 的归档文件就复用，不重复写入。
                    existing = None
                    try:
                        for candidate in target_dir.glob(f"{sha}.*"):
                            if (
                                candidate.is_file()
                                and not candidate.name.endswith(".tmp")
                                and candidate.stem == sha
                            ):
                                existing = candidate
                                break
                    except OSError:
                        existing = None
                    if existing is not None:
                        target = existing
                        try:
                            temp_path.unlink()
                        except OSError:
                            pass
                    else:
                        target = target_dir / f"{sha}{extension}"
                        try:
                            os.replace(temp_path, target)
                        except OSError:
                            if not target.is_file():
                                raise
                            try:
                                temp_path.unlink()
                            except OSError:
                                pass
                return {
                    "archive_path": os.path.abspath(str(target)),
                    "archive_sha256": sha,
                    "archive_size": written,
                }
            finally:
                if temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
        except Exception as exc:  # noqa: BLE001 - 媒体入库失败不能影响消息采集
            self._log.warning(
                "message_archive: 媒体入库失败 %s：%s", source, exc
            )
            return result

    # ------------------------------------------------------------ 附件列表

    def archive_attachment(self, attachment: dict[str, Any]) -> dict[str, Any]:
        """给一条附件补齐字段（就地修改），返回同一条目。"""
        if not isinstance(attachment, dict):
            return attachment
        attachment.setdefault("archive_path", "")
        attachment.setdefault("archive_sha256", "")
        attachment.setdefault("archive_size", 0)
        kind = str(attachment.get("kind") or "").strip().lower()
        if kind not in _ARCHIVED_KINDS:
            return attachment
        source = attachment_source_path(attachment)
        if not source:
            # 只有远端 URL 或元数据的附件：不尝试网络下载，保持未入库。
            return attachment
        archived = self.archive_file(source)
        attachment.update(archived)
        return attachment

    def archive_attachments(
        self, attachments: Iterable[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        result = []
        for attachment in attachments or []:
            if isinstance(attachment, dict):
                result.append(self.archive_attachment(attachment))
        return result

    # ------------------------------------------------------------ 统计

    def stats(self) -> dict[str, int]:
        """扫描 media 根目录：文件数 / 总字节 / 孤儿临时文件数。"""
        files = 0
        total_bytes = 0
        temp_files = 0
        if not self.root.is_dir():
            return {"files": 0, "bytes": 0, "temp_files": 0}
        try:
            entries = list(self.root.rglob("*"))
        except OSError:
            entries = []
        for path in entries:
            try:
                if not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            if path.name.startswith(".media-") and path.name.endswith(".tmp"):
                temp_files += 1
                continue
            files += 1
            total_bytes += stat.st_size
        return {"files": files, "bytes": total_bytes, "temp_files": temp_files}


def copy_tree_size(root: str | Path) -> int:
    """目录总字节数（不存在返回 0；仅用于测试/统计）。"""
    path = Path(root)
    if not path.is_dir():
        return 0
    total = 0
    try:
        for item in path.rglob("*"):
            if item.is_file():
                total += item.stat().st_size
    except OSError:
        return total
    return total


__all__ = [
    "DEFAULT_MAX_MEDIA_BYTES",
    "MediaArchiver",
    "attachment_source_path",
]
