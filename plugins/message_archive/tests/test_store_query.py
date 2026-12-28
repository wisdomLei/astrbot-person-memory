"""存储与只读查询 API：读写、scope 编码、按 message_id 查、按天汇总。"""

from __future__ import annotations

import json

from archive.query import (
    archive_stats,
    day_counts,
    day_path,
    decode_scope,
    encode_scope,
    find_message,
    iter_range,
    list_days,
    list_scopes,
    read_day,
    record_attachment_paths,
    scope_dir,
    summary_by_day,
)
from archive.store import MessageArchiveStore

SCOPE = "test_adapter:GroupMessage:123@chatroom"
OTHER_SCOPE = "test_adapter:FriendMessage:wxid_other"


def record(message_id: str, text: str, *, day: str = "2026-12-01", direction="in", attachments=None):
    return {
        "at": f"{day}T10:00:00+00:00",
        "ts": 1764583200.0,
        "day": day,
        "scope": SCOPE,
        "sender_id": "wxid_sender",
        "sender_name": "合成昵称",
        "message_id": message_id,
        "text": text,
        "direction": direction,
        "at_bot": False,
        "types": ["text"],
        "attachments": attachments or [],
    }


def test_encode_decode_scope_roundtrip_and_invalid():
    encoded = encode_scope(SCOPE)
    assert encoded == SCOPE.encode("utf-8").hex()
    assert decode_scope(encoded) == SCOPE
    assert decode_scope("zz") is None
    assert decode_scope("") is None
    assert decode_scope("00") is None
    assert decode_scope("01") is None  # 控制字符


def test_store_roundtrip_and_range(tmp_path):
    store = MessageArchiveStore(tmp_path / "messages")
    first = record("m-1", "第一条")
    second = record("m-2", "第二条", day="2026-12-02")
    assert store.append(SCOPE, first) is not None
    assert store.append(SCOPE, second) is not None
    assert store.append(SCOPE, dict(first, text="")) is None

    assert store.has_messages(SCOPE, "2026-12-01") is True
    assert store.has_messages(SCOPE, "2026-12-03") is False
    assert store.days(SCOPE) == ["2026-12-01", "2026-12-02"]
    assert store.scopes() == [SCOPE]
    assert [item["message_id"] for item in store.read_day(SCOPE, "2026-12-01")] == ["m-1"]
    assert [item["message_id"] for item in store.iter_range(SCOPE, "2026-12-01", "2026-12-02")] == [
        "m-1",
        "m-2",
    ]
    assert store.bytes_size(SCOPE) > 0
    assert not hasattr(store, "cleanup")
    assert not hasattr(store, "prune")
    path = store.day_path(SCOPE, "2026-12-01")
    assert path.is_file()
    line = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert line["scope"] == SCOPE
    assert line["attachments"] == []


def test_query_api_counts_and_search(tmp_path):
    root = tmp_path / "messages"
    store = MessageArchiveStore(root)
    store.append(SCOPE, record("m-1", "早上好"))
    store.append(
        SCOPE,
        record(
            "m-2",
            "[图片]",
            attachments=[{"kind": "image", "path": "", "file": "", "name": "", "size": 0}],
        ),
    )
    store.append(
        SCOPE,
        record("m-3", "机器人回复", direction="out"),
    )
    store.append(
        OTHER_SCOPE,
        dict(record("m-4", "另一个会话"), scope=OTHER_SCOPE),
    )

    assert list_scopes(root) == sorted([SCOPE, OTHER_SCOPE])
    assert list_days(root, SCOPE) == ["2026-12-01"]
    assert scope_dir(root, SCOPE).name == encode_scope(SCOPE)
    assert day_path(root, SCOPE, "20261201").name == "2026-12-01.jsonl"
    assert [item["message_id"] for item in read_day(root, SCOPE, "2026-12-01")] == [
        "m-1",
        "m-2",
        "m-3",
    ]

    counts = day_counts(root, SCOPE, "2026-12-01")
    assert counts == {
        "total": 3,
        "in": 2,
        "out": 1,
        "with_attachments": 1,
        "attachments": 1,
    }
    assert summary_by_day(root, SCOPE) == {"2026-12-01": counts}

    found = find_message(root, "m-2", scope=SCOPE)
    assert found is not None and found["text"] == "[图片]"
    assert find_message(root, ("nope", "m-4"))["text"] == "另一个会话"
    assert find_message(root, "missing") is None

    range_records = list(iter_range(root, SCOPE, "2026-12-01", "2026-12-01"))
    assert len(range_records) == 3

    stats = archive_stats(root)
    assert stats["scopes"] == 2
    assert stats["days"] == 1
    assert stats["files"] == 2
    assert stats["bytes"] > 0


def test_day_counts_and_paths_ignore_legacy_emoji_attachment(tmp_path):
    root = tmp_path / "messages"
    store = MessageArchiveStore(root)
    # 旧记录：Face 曾被误写成 kind=emoji 的伪附件（path 为空）。
    store.append(
        SCOPE,
        record(
            "m-emoji",
            "[表情]",
            attachments=[
                {"kind": "emoji", "path": "", "file": "", "name": "", "size": 0, "id": 14}
            ],
        ),
    )
    store.append(
        SCOPE,
        record(
            "m-img-emoji",
            "[图片][表情]",
            attachments=[
                {"kind": "image", "path": "/tmp/pic.png", "file": "", "name": "", "size": 5},
                {"kind": "emoji", "path": "", "file": "", "name": "", "size": 0, "id": 7},
            ],
        ),
    )

    counts = day_counts(root, SCOPE, "2026-12-01")
    assert counts["total"] == 2
    # 只有真实 image 计入；表情伪附件不计入附件数/含附件消息数。
    assert counts["attachments"] == 1
    assert counts["with_attachments"] == 1

    records = {item["message_id"]: item for item in read_day(root, SCOPE, "2026-12-01")}
    assert record_attachment_paths(records["m-emoji"]) == []
    assert record_attachment_paths(records["m-img-emoji"]) == ["/tmp/pic.png"]


def test_corrupt_lines_are_skipped(tmp_path):
    root = tmp_path / "messages"
    path = root / encode_scope(SCOPE) / "2026-12-01.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        "\n".join(
            [
                "{bad json",
                "[]",
                json.dumps(record("m-1", "有效记录"), ensure_ascii=False),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert [item["message_id"] for item in read_day(root, SCOPE, "2026-12-01")] == ["m-1"]
    assert day_counts(root, SCOPE, "2026-12-01")["total"] == 1
