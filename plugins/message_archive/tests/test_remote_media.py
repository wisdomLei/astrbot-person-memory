"""0.4.4：远端媒体下载入库、裸 resource_id 不再伪造路径、旧记录回填与展示。

全部使用本地临时 HTTP 服务（127.0.0.1 随机端口），不访问外网。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from archive import web
from archive.backfill import backfill_remote_media
from archive.config import load_settings
from archive.media import (
    MediaArchiver,
    attachment_has_local_file,
    attachment_source_path,
    is_http_url,
)
from archive.query import day_path
from archive.records import collect_attachments, inbound_record
from archive.stats_cache import get_stats_cache, reset_stats_cache
from archive.store import MessageArchiveStore

SCOPE = "test_adapter:GroupMessage:123@chatroom"
DAY = "2026-12-01"

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"remote-media-payload" * 4


class _Routes:
    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.requests: list[dict[str, str]] = []


def _make_handler(routes: _Routes):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # noqa: D401 - 静默测试日志
            return

        def do_GET(self):  # noqa: N802 - http.server 约定
            routes.requests.append({"path": self.path, **{k.lower(): v for k, v in self.headers.items()}})
            entry = routes.routes.get(self.path)
            if entry is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status, headers, body = entry
            if status == 302:
                self.send_response(302)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if callable(body):
                body = body()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


@pytest.fixture()
def http_server():
    routes = _Routes()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(routes))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, routes
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class Video:
    def __init__(self, *, path: str = "", file: str = "", url: str = "") -> None:
        self.path = path
        self.file = file
        self.url = url


class Plain:
    def __init__(self, text: str) -> None:
        self.text = text


class MessageObject:
    def __init__(self, chain, *, message_id="m-video", timestamp=1764550800.0):
        self.message = chain
        self.message_id = message_id
        self.timestamp = timestamp


class FakeEvent:
    def __init__(self, chain):
        self.message_obj = MessageObject(chain)
        self.unified_msg_origin = SCOPE

    def get_sender_id(self):
        return "wxid_sender"

    def get_sender_name(self):
        return "合成昵称"

    def get_self_id(self):
        return "wxid_bot"


# ---------- 下载入库 ----------


def test_fetch_remote_downloads_and_dedupes(http_server, tmp_path):
    base, routes = http_server
    routes.routes["/ok.bin"] = (200, {"Content-Type": "application/octet-stream"}, PNG_BYTES)
    archiver = MediaArchiver(tmp_path / "media", fetch_remote_enabled=True)

    result = archiver.fetch_remote(base + "/ok.bin", kind="image")
    digest = hashlib.sha256(PNG_BYTES).hexdigest()
    assert result["archive_sha256"] == digest
    assert result["archive_size"] == len(PNG_BYTES)
    assert Path(result["archive_path"]).read_bytes() == PNG_BYTES
    assert Path(result["archive_path"]).suffix == ".bin"
    # 带 User-Agent
    assert routes.requests and routes.requests[0]["user-agent"].startswith("AstrBot-message_archive")

    # 同内容去重：不同 URL/扩展名也只落一份
    routes.routes["/ok-again.png"] = (200, {}, PNG_BYTES)
    second = archiver.fetch_remote(base + "/ok-again.png", kind="image")
    assert second["archive_path"] == result["archive_path"]
    files = [p for p in (tmp_path / "media").rglob("*") if p.is_file()]
    assert files == [Path(result["archive_path"])]
    # 不残留临时文件
    assert not list((tmp_path / "media").rglob(".media-*.tmp"))


def test_fetch_remote_oversize_aborts_and_cleans(http_server, tmp_path, caplog):
    base, routes = http_server
    big = b"x" * 4096
    routes.routes["/big.bin"] = (200, {}, big)
    archiver = MediaArchiver(tmp_path / "media", fetch_remote_enabled=True, max_bytes=16)
    with caplog.at_level(logging.WARNING, logger="message_archive.media"):
        result = archiver.fetch_remote(base + "/big.bin", kind="video")
    assert result == {"archive_path": "", "archive_sha256": "", "archive_size": 0}
    assert any("超过大小上限" in record.message for record in caplog.records)
    assert not list((tmp_path / "media").rglob(".media-*.tmp"))
    assert not [p for p in (tmp_path / "media").rglob("*") if p.is_file()]


def test_fetch_remote_404_returns_empty(http_server, tmp_path, caplog):
    base, _routes = http_server
    archiver = MediaArchiver(tmp_path / "media", fetch_remote_enabled=True)
    with caplog.at_level(logging.WARNING, logger="message_archive.media"):
        result = archiver.fetch_remote(base + "/missing.bin", kind="file")
    assert result["archive_path"] == ""
    assert any("下载入库失败" in record.message for record in caplog.records)


def test_fetch_remote_timeout_returns_empty(http_server, tmp_path, caplog):
    base, routes = http_server

    def slow():
        time.sleep(2.0)
        return b"late"

    routes.routes["/slow.bin"] = (200, {}, slow)
    archiver = MediaArchiver(
        tmp_path / "media", fetch_remote_enabled=True, fetch_timeout_sec=1
    )
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="message_archive.media"):
        result = archiver.fetch_remote(base + "/slow.bin", kind="video")
    assert result["archive_path"] == ""
    assert time.monotonic() - started < 5
    assert not list((tmp_path / "media").rglob(".media-*.tmp"))


def test_fetch_remote_rejects_non_http_and_bad_redirect(http_server, tmp_path, caplog):
    base, routes = http_server
    routes.routes["/redirect-file"] = (
        302,
        {"Location": "file:///etc/passwd"},
        b"",
    )
    routes.routes["/redirect-ok"] = (302, {"Location": base + "/ok.bin"}, b"")
    routes.routes["/ok.bin"] = (200, {}, PNG_BYTES)
    archiver = MediaArchiver(tmp_path / "media", fetch_remote_enabled=True)

    assert is_http_url("https://x/y") is True
    assert is_http_url("ftp://x/y") is False
    assert is_http_url("file:///etc/passwd") is False

    with caplog.at_level(logging.WARNING, logger="message_archive.media"):
        assert archiver.fetch_remote("file:///etc/passwd")["archive_path"] == ""
        assert archiver.fetch_remote("ftp://example/x")["archive_path"] == ""
        assert archiver.fetch_remote(base + "/redirect-file", kind="file")["archive_path"] == ""
    # 合法 http 重定向可正常下载
    ok = archiver.fetch_remote(base + "/redirect-ok", kind="image")
    assert Path(ok["archive_path"]).read_bytes() == PNG_BYTES


def test_fetch_remote_disabled_does_nothing(http_server, tmp_path):
    base, routes = http_server
    routes.routes["/ok.bin"] = (200, {}, PNG_BYTES)
    archiver = MediaArchiver(tmp_path / "media")  # 默认不下载
    assert archiver.fetch_remote_enabled is False
    assert archiver.fetch_remote(base + "/ok.bin")["archive_path"] == ""
    assert routes.requests == []


# ---------- 裸 resource_id 不再伪造本地路径 ----------


def test_bare_resource_id_is_not_faked_as_path():
    url = "https://multimedia.nt.qq.com.cn/download?appid=1&fileid=abc&rkey=xyz"
    attachments = collect_attachments([Video(file="resource-id-123", url=url)])
    assert len(attachments) == 1
    item = attachments[0]
    assert item["kind"] == "video"
    assert item["path"] == ""  # 关键：不再 abspath 成 /AstrBot/<id>
    assert item["file"] == "resource-id-123"
    assert item["url"] == url
    # 相对路径只有在真实存在时才被接受
    assert attachment_source_path({"path": "", "file": "some-missing-name.mp4"}) == ""
    assert attachment_has_local_file({"path": "/AstrBot/resource-id-123"}) is False


def test_video_end_to_end_archives_remote_without_fake_path(http_server, tmp_path):
    base, routes = http_server
    routes.routes["/video.mp4"] = (200, {"Content-Type": "video/mp4"}, PNG_BYTES)
    data_dir = tmp_path / "archive-data"
    data_dir.mkdir()
    media_root = data_dir / "media"
    archiver = MediaArchiver(media_root, fetch_remote_enabled=True)
    event = FakeEvent(
        [Plain("看视频"), Video(file="resource-id-123", url=base + "/video.mp4")]
    )
    record = inbound_record(event, tz=timezone.utc, media_archiver=archiver)
    assert record is not None
    att = record["attachments"][0]
    assert att["path"] == ""
    assert att["file"] == "resource-id-123"
    assert att["url"] == base + "/video.mp4"
    assert att["archive_path"]
    assert Path(att["archive_path"]).read_bytes() == PNG_BYTES
    assert att["archive_size"] == len(PNG_BYTES)
    assert Path(att["archive_path"]).suffix == ".mp4"

    # 通过 web 展示侧：已入库视频可正常解析
    info = web.resolve_attachment(data_dir, record, 0)
    assert info["available"] is True
    assert info["source"] == "archive_path"


# ---------- 读取/展示远端未归档附件 ----------


def test_public_attachment_marks_remote_only(tmp_path):
    data_dir = tmp_path / "archive-data"
    fake_path = "/AstrBot/resource-id-123"
    url = "https://multimedia.nt.qq.com.cn/download?rkey=xyz"
    record = {
        "message_id": "m-old-video",
        "attachments": [
            {"kind": "video", "path": fake_path, "file": "resource-id-123", "url": url, "size": 0}
        ],
    }
    info = web.resolve_attachment(data_dir, record, 0)
    assert info["available"] is False
    assert info["remote"] is True
    assert info["reason"] == "remote_only"
    assert info["url"] == url
    public = web.public_attachment(info)
    assert public["remote"] is True
    assert public["url"] == url
    assert public["reason"] == "remote_only"
    assert "_path" not in public

    # 无本地文件也无 URL：仍按 not_found，不标记 remote。
    plain = web.resolve_attachment(
        data_dir, {"attachments": [{"kind": "video", "path": fake_path}]}, 0
    )
    assert plain["available"] is False
    assert plain["remote"] is False
    # 平台差异：Windows 下 /AstrBot/... 是非法相对路径，POSIX 下是绝对但不存在的路径。
    assert plain["reason"] in ("not_found", "invalid_path")


# ---------- 回填旧记录 ----------


def _write_old_video_record(messages_root: Path, url: str, *, message_id="old-video"):
    scope_dir = messages_root / SCOPE.encode("utf-8").hex()
    scope_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "at": f"{DAY}T10:00:00+00:00",
        "ts": 1764550800.0,
        "day": DAY,
        "scope": SCOPE,
        "sender_id": "sender-1",
        "sender_name": "合成发送者",
        "message_id": message_id,
        "text": "[视频]",
        "direction": "in",
        "at_bot": False,
        "types": ["video"],
        "attachments": [
            {
                "kind": "video",
                "path": "/AstrBot/resource-id-123",
                "file": "resource-id-123",
                "name": "",
                "size": 0,
                "url": url,
                "archive_path": "",
                "archive_sha256": "",
                "archive_size": 0,
            }
        ],
    }
    path = scope_dir / f"{DAY}.jsonl"
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def test_backfill_remote_media_dry_run_then_apply(http_server, tmp_path):
    base, routes = http_server
    routes.routes["/video.mp4"] = (200, {}, PNG_BYTES)
    data_dir = tmp_path / "archive-data"
    messages_root = data_dir / "messages"
    path = _write_old_video_record(messages_root, base + "/video.mp4")
    archiver = MediaArchiver(data_dir / "media", fetch_remote_enabled=True)
    reset_stats_cache(messages_root)

    before = path.stat()
    cache = get_stats_cache(messages_root)
    cache.scan_and_store(SCOPE, DAY, path, size=before.st_size, mtime_ns=before.st_mtime_ns)

    # dry-run：只统计，不下载、不写文件
    dry = backfill_remote_media(data_dir, dry_run=True, archiver=archiver)
    assert dry["dry_run"] is True
    assert dry["candidates"] == 1
    assert dry["archived"] == 0
    assert dry["updated_files"] == 0
    assert path.read_text(encoding="utf-8").count("archive_path\": \"\"") == 1

    # 正式回填：下载入库并原子写回
    report = backfill_remote_media(data_dir, archiver=archiver)
    assert report["candidates"] == 1
    assert report["archived"] == 1
    assert report["failed"] == 0
    assert report["bytes"] == len(PNG_BYTES)
    assert report["updated_files"] == 1
    assert report["dry_run"] is False

    updated = json.loads(path.read_text(encoding="utf-8").strip())
    att = updated["attachments"][0]
    assert att["archive_path"]
    assert Path(att["archive_path"]).read_bytes() == PNG_BYTES
    assert att["archive_sha256"] == hashlib.sha256(PNG_BYTES).hexdigest()
    assert att["archive_size"] == len(PNG_BYTES)
    assert att["size"] == len(PNG_BYTES)
    assert att["path"] == "/AstrBot/resource-id-123"  # 原字段保留
    assert att["url"].endswith("/video.mp4")

    # 天文件已改写 → stats 缓存按 size+mtime 自动失效（新指纹不命中，会重扫）
    after = path.stat()
    assert after.st_size != before.st_size or after.st_mtime_ns != before.st_mtime_ns
    assert cache.get_cached(SCOPE, DAY, size=after.st_size, mtime_ns=after.st_mtime_ns) is None

    # 展示侧现在可用
    info = web.resolve_attachment(data_dir, updated, 0)
    assert info["available"] is True


def test_backfill_remote_media_failed_url_counts_failed(http_server, tmp_path):
    base, _routes = http_server
    data_dir = tmp_path / "archive-data"
    messages_root = data_dir / "messages"
    path = _write_old_video_record(messages_root, base + "/expired.mp4")
    original = path.read_text(encoding="utf-8")
    archiver = MediaArchiver(data_dir / "media", fetch_remote_enabled=True)

    report = backfill_remote_media(data_dir, archiver=archiver)
    assert report["candidates"] == 1
    assert report["archived"] == 0
    assert report["failed"] == 1
    assert report["updated_files"] == 0
    # 下载失败不删除、不改写记录
    assert path.read_text(encoding="utf-8") == original


def test_backfill_skips_local_and_archived_attachments(tmp_path):
    data_dir = tmp_path / "archive-data"
    messages_root = data_dir / "messages"
    scope_dir = messages_root / SCOPE.encode("utf-8").hex()
    scope_dir.mkdir(parents=True)
    local = tmp_path / "local.mp4"
    local.write_bytes(b"local-video")
    archived = tmp_path / "archived.mp4"
    archived.write_bytes(b"archived-video")
    record = {
        "at": f"{DAY}T10:00:00+00:00",
        "ts": 1764550800.0,
        "day": DAY,
        "scope": SCOPE,
        "text": "[视频]",
        "direction": "in",
        "types": ["video"],
        "attachments": [
            {"kind": "video", "path": str(local), "url": "http://example/x.mp4"},
            {
                "kind": "video",
                "path": "",
                "url": "http://example/y.mp4",
                "archive_path": str(archived),
                "archive_sha256": "abc",
                "archive_size": 14,
            },
            {"kind": "emoji", "path": "", "url": "http://example/e.png"},
        ],
    }
    (scope_dir / f"{DAY}.jsonl").write_text(
        json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    report = backfill_remote_media(data_dir, archiver=MediaArchiver(data_dir / "media"))
    # 有本地文件 / 已入库 / emoji 都不是候选
    assert report["candidates"] == 0
    assert report["archived"] == 0


# ---------- 配置 ----------


def test_settings_and_schema_expose_remote_fetch_options():
    settings = load_settings({}, Path("/tmp/plugin-data"))
    assert settings.media_fetch_remote_enabled is True
    assert settings.media_fetch_timeout_sec == 30
    clamped = load_settings(
        {"media_fetch_remote_enabled": False, "media_fetch_timeout_sec": 0},
        Path("/tmp/plugin-data"),
    )
    assert clamped.media_fetch_remote_enabled is False
    assert clamped.media_fetch_timeout_sec == 1

    plugin_root = Path(__file__).resolve().parents[1]
    schema = json.loads((plugin_root / "_conf_schema.json").read_text(encoding="utf-8"))
    assert schema["media_fetch_remote_enabled"]["default"] is True
    assert schema["media_fetch_timeout_sec"]["default"] == 30


# ---------- 管理端接口 ----------


class _FakeRequest:
    def __init__(self, *, username=None, query=None):
        self.username = username
        self.query = query or {}


class _FakeContext:
    def get_config(self):
        return {"dashboard": {"username": "admin"}}


class _FakeBackfillPlugin:
    def __init__(self, calls):
        self.settings = None
        self.context = _FakeContext()
        self.setup_error = ""
        self.calls = calls

    async def backfill_remote_media(self, *, dry_run=False):
        self.calls.append(dry_run)
        return {"candidates": 2, "archived": 1, "failed": 1, "skipped": 0, "bytes": 10}


@pytest.mark.skipif(web.json_response is None, reason="需要 AstrBot Web API 模块")
def test_backfill_remote_api_admin_guard(monkeypatch):
    import asyncio

    calls: list[bool] = []
    api = web.ArchiveWebAPI(_FakeBackfillPlugin(calls))

    monkeypatch.setattr(web, "request", _FakeRequest(username="viewer", query={}))
    denied = asyncio.run(api.api_backfill_remote())
    assert denied.status_code == 403
    assert calls == []

    monkeypatch.setattr(web, "request", _FakeRequest(username="admin", query={"dry_run": "1"}))
    ok = asyncio.run(api.api_backfill_remote())
    assert ok.status_code == 200
    body = json.loads(ok.body.decode("utf-8"))
    assert body["archived"] == 1
    assert body["isAdmin"] is True
    assert calls == [True]

    # 插件不支持时返回 501，不泄露内部异常
    class _NoMethod:
        settings = None
        context = _FakeContext()
        setup_error = ""

    monkeypatch.setattr(web, "request", _FakeRequest(username="admin", query={}))
    missing = asyncio.run(web.ArchiveWebAPI(_NoMethod()).api_backfill_remote())
    assert missing.status_code == 501
