"""ID 生成：实体用 26 字符 ULID 风格 ID，记忆点用稳定哈希 ID。

算法参考作者本人的 wx-bot：

- 实体 ID：48 位毫秒时间戳 + 80 位熵（前 16 位是同毫秒计数器），
  Crockford base32 小写，26 字符；同一进程内严格递增。
- 记忆点 ID：``pt-YYYYMMDD-`` + ``sha256(scope|content)[:6 字节]`` 的 12 位
  hex。同一内容重复抽取得到同一 ID，因此重跑是覆盖而不是重复。

字符表为 Crockford base32 小写：``0123456789abcdefghjkmnpqrstvwxyz``（去掉 i/l/o/u）。
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from datetime import date, datetime

ID_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"
ID_LENGTH = 26
ID_TIME_CHARS = 10
ID_RANDOM_CHARS = 16


def _encode_bits(source: bytes, skip_bits: int, out_len: int) -> str:
    """从 source 的 skip_bits 处起每 5 位映射成一个字符。"""
    output: list[str] = []
    position = skip_bits
    for _ in range(out_len):
        value = 0
        for bit in range(5):
            byte_index = position // 8
            bit_index = 7 - position % 8
            if byte_index < len(source) and (source[byte_index] >> bit_index) & 1:
                value |= 1 << (4 - bit)
            position += 1
        output.append(ID_ALPHABET[value])
    return "".join(output)


class _IdState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last_ms = 0
        self.counter = 0


_STATE = _IdState()


def new_id(now: datetime | None = None, entropy: bytes | None = None) -> str:
    """返回一个新的 26 字符实体 ID。

    ``now`` / ``entropy`` 只用于单测：生产路径不传，使用系统时间与
    ``secrets.token_bytes``。
    """
    if now is None:
        ms = int(time.time() * 1000)
    else:
        if now.tzinfo is None:
            ms = int(now.timestamp() * 1000)
        else:
            ms = int(now.timestamp() * 1000)

    with _STATE.lock:
        if ms < _STATE.last_ms:
            ms = _STATE.last_ms
        if ms == _STATE.last_ms:
            _STATE.counter += 1
            if _STATE.counter == 0:
                ms += 1
                _STATE.counter = 0
        else:
            _STATE.counter = 0
        counter = _STATE.counter
        _STATE.last_ms = ms

    if entropy is None:
        entropy_bytes = bytearray(secrets.token_bytes(10))
    else:
        entropy_bytes = bytearray(entropy)
        if len(entropy_bytes) < 10:
            entropy_bytes.extend(b"\x00" * (10 - len(entropy_bytes)))
        entropy_bytes = entropy_bytes[:10]
    entropy_bytes[0] = (counter >> 8) & 0xFF
    entropy_bytes[1] = counter & 0xFF

    stamp = int(ms).to_bytes(8, "big", signed=False)
    return _encode_bits(stamp, 14, ID_TIME_CHARS) + _encode_bits(
        bytes(entropy_bytes), 0, ID_RANDOM_CHARS
    )


def is_id(value: str) -> bool:
    """是否是 ``new_id`` 产生的形状（不校验时间戳与计数器）。"""
    if not isinstance(value, str) or len(value) != ID_LENGTH:
        return False
    return all(character in ID_ALPHABET for character in value)


def day_stamp(day: date | datetime | str) -> str:
    """把日期转成 ``YYYYMMDD``；非法输入抛 ``ValueError``。"""
    if isinstance(day, datetime):
        return day.strftime("%Y%m%d")
    if isinstance(day, date):
        return day.strftime("%Y%m%d")
    text = str(day or "").strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        text = text.replace("-", "")
    if len(text) != 8 or not text.isdigit():
        raise ValueError(f"非法日期：{day!r}")
    return text


def stable_point_id(day: date | datetime | str, scope: str, content: str) -> str:
    """稳定记忆点 ID；与 Go ``stablePointID`` 完全一致。"""
    key = f"{scope}|{content}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return f"pt-{day_stamp(day)}-{digest}"
