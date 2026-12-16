"""LLMClient 的 provider 解析链测试。

线上出过「provider 明明加载了、插件却报没有可用模型」的问题：按会话 umo 去解析
时拿到 None，而插件原来直接失败。这里覆盖四档兜底：插件指定 → 全局默认 →
会话默认 → 第一个聊天 provider。
"""

from __future__ import annotations

import asyncio
import unittest
import unittest.mock
from types import SimpleNamespace

from memory import llm as llm_module
from memory.llm import LLMClient, LLMError


class FakeProvider:
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[dict] = []

    async def text_chat(self, **kwargs):  # noqa: ANN003 - 与 AstrBot 签名对齐
        self.calls.append(kwargs)
        return SimpleNamespace(completion_text='{"facts": []}')


class FakeContext:
    def __init__(
        self,
        *,
        by_id: dict[str, FakeProvider] | None = None,
        global_provider: FakeProvider | None = None,
        session_provider: FakeProvider | None = None,
        insts: list | None = None,
        raise_on_session: bool = False,
    ) -> None:
        self._by_id = by_id or {}
        self._global = global_provider
        self._session = session_provider
        self._raise_on_session = raise_on_session
        self.provider_manager = SimpleNamespace(provider_insts=insts or [])
        self.session_calls: list[str | None] = []

    def get_provider_by_id(self, provider_id: str):
        return self._by_id.get(provider_id)

    async def get_using_provider_async(self, umo: str | None = None):
        self.session_calls.append(umo)
        if umo is None:
            return self._global
        if self._raise_on_session:
            raise ValueError("provider 类型不对")
        return self._session


def make_client(context: FakeContext, digest_provider_id: str = "") -> LLMClient:
    settings = SimpleNamespace(digest_provider_id=digest_provider_id)
    return LLMClient(context, settings)


class ProviderResolutionTest(unittest.TestCase):
    def test_prefers_configured_provider_id(self) -> None:
        picked = FakeProvider("configured")
        other = FakeProvider("global")
        client = make_client(
            FakeContext(by_id={"modelscope/auto/demo": picked}, global_provider=other),
            digest_provider_id="modelscope/auto/demo",
        )
        provider = asyncio.run(client._provider("scope"))
        self.assertIs(provider, picked)

    def test_falls_back_when_configured_id_is_missing(self) -> None:
        fallback = FakeProvider("global")
        context = FakeContext(global_provider=fallback)
        client = make_client(context, digest_provider_id="不存在的模型")
        provider = asyncio.run(client._provider("scope"))
        self.assertIs(provider, fallback)
        self.assertEqual(context.session_calls, [None])

    def test_uses_session_provider_when_global_missing(self) -> None:
        session = FakeProvider("session")
        context = FakeContext(global_provider=None, session_provider=session)
        client = make_client(context)
        provider = asyncio.run(client._provider("wechat_golem_default:GroupMessage:123@chatroom"))
        self.assertIs(provider, session)
        self.assertEqual(context.session_calls, [None, "wechat_golem_default:GroupMessage:123@chatroom"])

    def test_survives_session_lookup_error(self) -> None:
        inst = FakeProvider("first")
        context = FakeContext(
            global_provider=None,
            session_provider=None,
            insts=[object(), inst],
            raise_on_session=True,
        )
        client = make_client(context)
        provider = asyncio.run(client._provider("scope"))
        self.assertIs(provider, inst)

    @unittest.mock.patch.object(llm_module, "PROVIDER_RETRY_DELAYS", (0.0,))
    def test_reports_reasons_when_nothing_resolves(self) -> None:
        context = FakeContext(global_provider=None, session_provider=None, insts=[])
        client = make_client(context)
        with self.assertRaises(LLMError) as ctx:
            asyncio.run(client._provider("scope"))
        self.assertTrue(ctx.exception.retryable)
        self.assertIn("没有可用的对话模型", str(ctx.exception))

    @unittest.mock.patch.object(llm_module, "PROVIDER_RETRY_DELAYS", (0.0, 0.0))
    def test_retries_when_provider_appears_late(self) -> None:
        late = FakeProvider("late")

        class LateContext(FakeContext):
            def __init__(self) -> None:
                super().__init__(global_provider=None)
                self.polls = 0

            async def get_using_provider_async(self, umo: str | None = None):
                self.polls += 1
                return late if self.polls > 2 else None

        client = make_client(LateContext())
        provider = asyncio.run(client._provider("scope"))
        self.assertIs(provider, late)

    def test_wait_ready_polls_until_provider_exists(self) -> None:
        ready = FakeProvider("ready")

        class SlowContext(FakeContext):
            def __init__(self) -> None:
                super().__init__(global_provider=None)
                self.polls = 0

            async def get_using_provider_async(self, umo: str | None = None):
                self.polls += 1
                return ready if self.polls >= 2 else None

        client = make_client(SlowContext())
        self.assertTrue(asyncio.run(client.wait_ready(timeout=2.0, interval=0.01)))

    def test_wait_ready_gives_up_after_timeout(self) -> None:
        client = make_client(FakeContext(global_provider=None))
        self.assertFalse(asyncio.run(client.wait_ready(timeout=0.05, interval=0.01)))

    def test_ask_uses_resolved_provider(self) -> None:
        provider = FakeProvider("global")
        client = make_client(FakeContext(global_provider=provider))
        text = asyncio.run(client.ask("sys", "user", scope="scope"))
        self.assertEqual(text, '{"facts": []}')
        self.assertEqual(len(provider.calls), 1)


if __name__ == "__main__":
    unittest.main()
