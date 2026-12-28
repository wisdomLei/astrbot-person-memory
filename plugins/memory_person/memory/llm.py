"""LLM 调用封装：provider 解析、超时、JSON 提取。

不依赖 astrbot 的部分（``strip_code_fence`` / ``extract_json``）可以在纯
Python 单测里直接使用；真正的 ``LLMClient`` 只调用 AstrBot 的公开 provider
接口，不直接发 HTTP 请求。

注意：AstrBot 的 ``Provider.text_chat`` 不保证透传 ``max_tokens``，这里仍按
固定常量传参（尽力而为），并在提示词里约束输出规模。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from typing import Any

try:  # 纯单测环境下没有 astrbot
    from astrbot.api import logger  # type: ignore[attr-defined]
except Exception:  # pragma: no cover - 只在没有 AstrBot 时走这里
    logger = logging.getLogger(__name__)


#: 解析不到 provider 时的重试间隔（秒）。第一档 0 表示先直接试一次。
PROVIDER_RETRY_DELAYS = (0.0, 2.0, 5.0, 15.0)


class LLMError(RuntimeError):
    """一次模型调用失败。

    ``retryable`` 表示同样的请求稍后重试是否有意义：网络/超时是 True，
    返回非法 JSON 是 False；没有可用模型也是 True —— 宿主刚启动时
    provider 还没注册，过几秒就有了。
    """

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


def strip_code_fence(value: str) -> str:
    """去掉模型回复外层的 ``` / ```json 围栏。"""
    text = (value or "").strip()
    if not text.startswith("```"):
        return text
    text = text[3:]
    if text.startswith("json"):
        text = text[4:]
    elif text.startswith("JSON"):
        text = text[4:]
    end = text.rfind("```")
    if end >= 0:
        text = text[:end]
    return text.strip()


def extract_json(value: str) -> Any:
    """从模型回复里提取 JSON，容忍围栏和前后废话。

    先直接解析；失败则从第一个 ``{`` / ``[`` 起用 ``raw_decode`` 解析，
    这样 "好的，结果如下：{...}" 也能读。仍然失败抛 ``ValueError``。
    """
    text = strip_code_fence(value)
    if not text:
        raise ValueError("模型返回空内容")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    starts = [index for index in (text.find("{"), text.find("[")) if index >= 0]
    if not starts:
        raise ValueError("模型返回里没有 JSON")
    decoder = json.JSONDecoder()
    last_error: Exception | None = None
    for start in sorted(starts):
        try:
            parsed, _ = decoder.raw_decode(text[start:])
            return parsed
        except json.JSONDecodeError as exc:
            last_error = exc
    raise ValueError(f"模型返回的 JSON 无法解析：{last_error}")


class LLMClient:
    """按 scope 解析 provider，并把一次聊天调用收敛成字符串。"""

    def __init__(self, context: Any, settings: Any) -> None:
        self.context = context
        self.settings = settings

    async def _provider_once(self, scope: str) -> Any:
        """按「插件指定 → 全局默认 → 会话默认 → 第一个聊天 provider」依次解析。

        摘要跑的是后台任务，不该因为某条解析路径拿不到模型就整晚停摆，
        所以每一档都兜底，失败原因汇总到最后的错误里。
        """
        provider_id = str(getattr(self.settings, "digest_provider_id", "") or "").strip()
        reasons: list[str] = []

        if provider_id:
            provider = self._provider_by_id(provider_id)
            if provider is not None:
                return provider
            reasons.append(f"插件指定的 provider「{provider_id}」没有注册")

        provider = await self._provider_from_context(umo=None, reasons=reasons)
        if provider is not None:
            return provider

        if scope:
            provider = await self._provider_from_context(umo=scope, reasons=reasons)
            if provider is not None:
                return provider

        provider = self._first_chat_provider()
        if provider is not None:
            logger.warning(
                "memory_person: 没有解析到默认 provider，退回到第一个聊天 provider（%s）",
                "；".join(reasons),
            )
            return provider

        raise LLMError(
            "没有可用的对话模型（请在插件配置里指定摘要 provider）："
            + ("；".join(reasons) or "provider 列表为空"),
            retryable=True,
        )

    async def _provider(self, scope: str) -> Any:
        """解析 provider，拿不到就退避重试。

        宿主刚启动时 provider 还没注册进实例表，启动补跑如果立刻开跑会整批报
        「没有可用的对话模型」。这里按 ``PROVIDER_RETRY_DELAYS`` 重试几次，
        把启动竞态吃掉；仍然拿不到才把最后一次的错误抛出去。
        """
        last: LLMError | None = None
        for delay in PROVIDER_RETRY_DELAYS:
            if delay:
                await asyncio.sleep(delay)
            try:
                return await self._provider_once(scope)
            except LLMError as exc:
                if not exc.retryable:
                    raise
                last = exc
        if last is not None:
            logger.warning("memory_person: 多次重试后仍没有可用 provider：%s", last)
            raise last
        raise LLMError("没有可用的对话模型", retryable=True)

    async def wait_ready(
        self,
        *,
        timeout: float = 60.0,
        interval: float = 1.0,
        scope: str = "",
    ) -> bool:
        """等到宿主注册出 provider 为止；超时返回 False，不抛异常。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout))
        while True:
            try:
                await self._provider_once(scope)
                return True
            except LLMError:
                if loop.time() >= deadline:
                    return False
                await asyncio.sleep(max(0.05, float(interval)))

    def _provider_by_id(self, provider_id: str) -> Any:
        getter = getattr(self.context, "get_provider_by_id", None)
        if not callable(getter):
            return None
        try:
            return getter(provider_id)
        except Exception as exc:  # noqa: BLE001 - provider 接口异常类型不固定
            logger.warning("memory_person: 按 id 取 provider 失败：%s", exc)
            return None

    async def _provider_from_context(self, *, umo: str | None, reasons: list[str]) -> Any:
        getter = getattr(self.context, "get_using_provider_async", None)
        if not callable(getter):
            return None
        try:
            provider = await getter(umo=umo)
        except Exception as exc:  # noqa: BLE001 - provider 接口异常类型不固定
            reasons.append(f"取默认 provider（umo={umo or '全局'}）失败：{exc}")
            return None
        if provider is None:
            reasons.append(f"默认 provider（umo={umo or '全局'}）为空")
        return provider

    def _first_chat_provider(self) -> Any:
        manager = getattr(self.context, "provider_manager", None)
        insts = getattr(manager, "provider_insts", None) or []
        for provider in insts:
            if callable(getattr(provider, "text_chat", None)):
                return provider
        return None

    async def ask(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        scope: str = "",
        timeout: float = 420.0,
        temperature: float = 0.2,
    ) -> str:
        provider = await self._provider(scope)
        chat = getattr(provider, "text_chat", None)
        if not callable(chat):
            raise LLMError("provider 不支持 text_chat", retryable=False)
        kwargs: dict[str, Any] = {
            "prompt": user_prompt,
            "system_prompt": system_prompt,
            "contexts": [],
        }
        # 只有 provider 显式声明 temperature 参数时才透传：AstrBot 默认
        # Provider.text_chat 只接受 **kwargs 且会忽略它，部分严格实现则会在
        # 收到未知参数时抛 TypeError。
        try:
            parameters = inspect.signature(chat).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "temperature" in parameters:
            kwargs["temperature"] = temperature
        try:
            response = await asyncio.wait_for(
                chat(**kwargs),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise LLMError(f"模型调用超时（{timeout:.0f}s）", retryable=True) from exc
        except Exception as exc:  # noqa: BLE001 - provider 的异常类型不固定
            raise LLMError(f"模型调用失败：{exc}", retryable=True) from exc
        text = getattr(response, "completion_text", "")
        if not text:
            chain = getattr(response, "result_chain", None)
            if chain is not None:
                text = getattr(chain, "get_plain_text", lambda: "")()
        text = str(text or "")
        if not text.strip():
            raise LLMError("模型返回空内容", retryable=True)
        return text

    async def ask_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        scope: str = "",
        timeout: float = 420.0,
        temperature: float = 0.2,
    ) -> Any:
        text = await self.ask(
            system_prompt,
            user_prompt,
            scope=scope,
            timeout=timeout,
            temperature=temperature,
        )
        try:
            return extract_json(text)
        except ValueError as exc:
            raise LLMError(str(exc), retryable=False) from exc
