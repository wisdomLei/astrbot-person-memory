"""记忆插件的本地存储与只读检索。

这个包刻意不导入 ``astrbot``：它只做 markdown 读写、索引和检索，便于在
不启动 AstrBot 的情况下用 pytest 覆盖。与宿主交互的代码全部在 ``main.py``。
"""

from .model import Entry, Relation, sanitize_id
from .store import MemoryStore, StoreStats
from .search import SearchResult, MemoryService, ScopeNotAllowed

__all__ = [
    "Entry",
    "Relation",
    "sanitize_id",
    "MemoryStore",
    "StoreStats",
    "SearchResult",
    "MemoryService",
    "ScopeNotAllowed",
]
