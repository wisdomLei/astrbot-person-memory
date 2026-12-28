"""归档媒体文件：按内容 sha256 去重复制进归档私有目录。

目录布局::

    <data_root>/media/<sha256 前两位>/<sha256><ext>

约束：

* 本地源文件优先（组件的 ``path`` / ``file``）；本地没有可用文件但附件带
  http/https ``url`` 时，可按配置（``media_fetch_remote_enabled``）下载后入库；
* 任何失败（找不到、超限、超时、网络错误、IO 异常）只记日志，绝不抛出，
  避免影响消息采集；
* 同内容去重（内容寻址）；先写同目录临时文件，``fsync`` 后原子落位；
* 单文件大小上限可配置（``media_max_mb``，默认 50 MiB）；下载同样遵守；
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
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

LOGGER = logging.getLogger("message_archive.media")

DEFAULT_MAX_MEDIA_BYTES = 50 * 1024 * 1024
DEFAULT_FETCH_TIMEOUT_SEC = 30
DEFAULT_USER_AGENT = "AstrBot-message_archive/0.4.4 (+https://github.com/AstrBotDevs/AstrBot)"
_CHUNK_SIZE = 1024 * 1024
_SAFE_EXT = re.compile(r"^\.[a-z0-9]{1,10}$")
_ARCHIVED_KINDS = frozenset({"image", "voice", "video", "file"})
# 远端 URL 没有可用扩展名时按类型给的兜底扩展名（不影响去重键，仅影响文件名）。
_DEFAULT_EXT_BY_KIND = {
    "image": ".jpg",
    "voice": ".amr",
    "video": ".mp4",
    "file": "",
}
# 下载时的最大重定向层数（urllib 默认 10，这里显式收紧到更保守的值）。
_MAX_REDIRECTS = 5


class _MediaTooLarge(ValueError):
    """下载时超过大小上限的内部异常（仅用于中断读取）。"""


class _LimitedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """限制重定向层数并拒绝跳到非 http(s) 地址的处理器。"""

    max_repeats = _MAX_REDIRECTS
    max_redirections = _MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_http_url(newurl):
            raise urllib.error.HTTPError(
                newurl, code, f"重定向到非 http(s) 地址：{newurl}", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def is_http_url(value: Any) -> bool:
    """是否为 http/https URL（仅这两种协议允许下载）。"""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def _absolute_if_exists(text: str) -> str:
    """相对路径只有在当前工作目录下确实存在时才接受；绝对路径原样返回。"""
    try:
        if os.path.isabs(text):
            return os.path.abspath(text)
    except OSError:
        return ""
    try:
        if os.path.exists(text):
            return os.path.abspath(text)
    except OSError:
        return ""
    return ""


def _local_path_from_file(value: Any) -> str:
    """把组件 ``file`` 字段转成本地路径。

    只接受 ``file://`` URI、绝对路径、或确实存在于当前工作目录的相对路径；
    裸 resource_id、不存在的相对文件名、http(s)/base64/data 等一律返回 ``""``，
    避免把资源 ID 伪造成并不存在的本地路径。
    """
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
    return _absolute_if_exists(text)


def attachment_source_path(attachment: dict[str, Any]) -> str:
    """从附件条目里取可读的本地源文件路径（``path`` 优先，其次 ``file``）。

    只返回记录里写明的路径，不校验是否存在（存在性由调用方按需检查）。
    """
    path = str(attachment.get("path") or "").strip()
    if path:
        return path
    return _local_path_from_file(attachment.get("file"))


def attachment_has_local_file(attachment: dict[str, Any]) -> bool:
    """附件是否有真实可读的本地文件（存在且是文件）。"""
    source = attachment_source_path(attachment)
    if not source:
        return False
    try:
        return os.path.isfile(source)
    except OSError:
        return False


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
        fetch_remote_enabled: bool = False,
        fetch_timeout_sec: int = DEFAULT_FETCH_TIMEOUT_SEC,
        user_agent: str = DEFAULT_USER_AGENT,
        logger: logging.Logger | None = None,
    ) -> None:
        self.root = Path(media_root)
        self.enabled = bool(enabled)
        self.max_bytes = max(0, int(max_bytes))
        self.fetch_remote_enabled = bool(fetch_remote_enabled)
        self.fetch_timeout_sec = max(0, int(fetch_timeout_sec))
        self.user_agent = user_agent or DEFAULT_USER_AGENT
        self._log = logger or LOGGER
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 落位

    def _place_temp(
        self, temp_path: Path, sha: str, written: int, extension: str
    ) -> dict[str, Any]:
        """把已下/已写到 ``temp_path`` 的内容原子落位到内容寻址路径。"""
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

    # ------------------------------------------------------------ 单条入库

    def archive_file(
        self, source: str | Path, *, extension: str | None = None
    ) -> dict[str, Any]:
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
                resolved_ext = (
                    extension
                    if extension is not None
                    else _safe_extension(str(source_path))
                )
                return self._place_temp(temp_path, sha, written, resolved_ext)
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

    # ------------------------------------------------------------ 远端下载入库

    def fetch_remote(self, url: str, *, kind: str = "") -> dict[str, Any]:
        """下载远端 URL 到临时文件后按内容寻址入库。

        * 只接受 http/https；跟随重定向（并校验最终地址仍是 http/https）；
        * 遵守 ``max_bytes``（流式读取，超限立即中止并清理临时文件）；
        * 遵守 ``fetch_timeout_sec`` 总超时（socket 超时 + 读取过程总时限）；
        * 任何失败只记 WARNING 并返回空 ``archive_*``，绝不抛出。
        """
        result = {"archive_path": "", "archive_sha256": "", "archive_size": 0}
        if not self.enabled or not self.fetch_remote_enabled:
            return result
        if not is_http_url(url):
            self._log.warning(
                "message_archive: 远端媒体地址不是 http(s)，跳过下载：%s", url
            )
            return result
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._log.warning("message_archive: 无法创建媒体目录 %s：%s", self.root, exc)
            return result
        handle, temp_name = tempfile.mkstemp(
            prefix=".media-", suffix=".tmp", dir=str(self.root)
        )
        try:
            os.close(handle)
        except OSError:
            pass
        temp_path = Path(temp_name)
        timeout = self.fetch_timeout_sec if self.fetch_timeout_sec > 0 else None
        deadline = (
            time.monotonic() + self.fetch_timeout_sec
            if self.fetch_timeout_sec > 0
            else None
        )
        try:
            digest = hashlib.sha256()
            written = 0
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": self.user_agent,
                    "Accept": "*/*",
                },
            )
            opener = urllib.request.build_opener(_LimitedRedirectHandler())
            with opener.open(request, timeout=timeout) as response:
                final_url = response.geturl() or url
                if not is_http_url(final_url):
                    raise ValueError(f"重定向到非 http(s) 地址：{final_url}")
                length = response.headers.get("Content-Length")
                if length and self.max_bytes > 0:
                    try:
                        declared = int(length)
                    except (TypeError, ValueError):
                        declared = 0
                    if declared > self.max_bytes:
                        raise _MediaTooLarge(
                            f"远端媒体超过大小上限（{declared} > {self.max_bytes} 字节）"
                        )
                with temp_path.open("wb") as destination:
                    while True:
                        if deadline is not None and time.monotonic() > deadline:
                            raise TimeoutError(
                                f"远端媒体下载超时（>{self.fetch_timeout_sec} 秒）"
                            )
                        chunk = response.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        written += len(chunk)
                        if self.max_bytes > 0 and written > self.max_bytes:
                            raise _MediaTooLarge(
                                f"远端媒体下载时超过大小上限（{self.max_bytes} 字节）"
                            )
                        digest.update(chunk)
                        destination.write(chunk)
                    destination.flush()
                    try:
                        os.fsync(destination.fileno())
                    except OSError:
                        pass
            sha = digest.hexdigest()
            extension = _safe_extension(urlparse(url).path) or _DEFAULT_EXT_BY_KIND.get(
                kind, ""
            )
            return self._place_temp(temp_path, sha, written, extension)
        except _MediaTooLarge as exc:
            self._log.warning("message_archive: 远端媒体超过大小上限，跳过入库 %s：%s", url, exc)
            return result
        except Exception as exc:  # noqa: BLE001 - 下载失败不能影响消息采集
            self._log.warning("message_archive: 远端媒体下载入库失败 %s：%s", url, exc)
            return result
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------ 附件列表

    def archive_attachment(self, attachment: dict[str, Any]) -> dict[str, Any]:
        """给一条附件补齐字段（就地修改），返回同一条目。"""
        if not isinstance(attachment, dict):
            return attachment
        attachment.setdefault("archive_path", "")
        attachment.setdefault("archive_sha256", "")
        attachment.setdefault("archive_size", 0)
        if not self.enabled:
            return attachment
        kind = str(attachment.get("kind") or "").strip().lower()
        if kind not in _ARCHIVED_KINDS:
            return attachment
        source = attachment_source_path(attachment)
        if source and os.path.isfile(source):
            archived = self.archive_file(source)
            if archived.get("archive_path"):
                attachment.update(archived)
            return attachment
        # 本地没有可用源文件（空路径、裸 resource_id 或记录里的路径已不存在）：
        # 如附件带 http/https url 且开启远端下载，则下载入库；否则保持未入库。
        url = str(attachment.get("url") or "").strip()
        if url and self.fetch_remote_enabled:
            archived = self.fetch_remote(url, kind=kind)
            if archived.get("archive_path"):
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
    "DEFAULT_FETCH_TIMEOUT_SEC",
    "DEFAULT_MAX_MEDIA_BYTES",
    "DEFAULT_USER_AGENT",
    "MediaArchiver",
    "attachment_has_local_file",
    "attachment_source_path",
    "is_http_url",
]
