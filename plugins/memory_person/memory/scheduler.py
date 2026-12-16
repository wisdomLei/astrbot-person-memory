"""每日摘要调度：启动补跑 + 每日定时 + 去重/复核 pass。

调度流程参考作者本人的 wx-bot：

1. 启动时先补跑最近 ``digest_lookback`` 天（默认 7 天，永远不含当天），
   未完成的天没有天标记，下次会重试；
2. 补跑后执行一次跨日去重与证据复核；
3. 之后每天 ``digest_hour:digest_minute``（默认 04:00，本地时区）再跑一轮。

调度器只依赖 ``DigestRunner``，可以注入假时钟单测。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Any, Callable

DEFAULT_HOUR = 4
DEFAULT_MINUTE = 0
DEFAULT_LOOKBACK = 7


class DigestScheduler:
    """单个插件实例的摘要定时器。"""

    def __init__(
        self,
        runner: Any,
        settings: Any,
        tz: Any,
        *,
        logger: logging.Logger | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.runner = runner
        self.settings = settings
        self.tz = tz
        self.logger = logger or logging.getLogger("memory_person.scheduler")
        self._now = now or (lambda: datetime.now(self.tz))
        self._task: asyncio.Task | None = None

    # ---------- 时间计算 ----------

    @property
    def hour(self) -> int:
        return int(getattr(self.settings, "digest_hour", DEFAULT_HOUR) or 0)

    @property
    def minute(self) -> int:
        return int(getattr(self.settings, "digest_minute", DEFAULT_MINUTE) or 0)

    @property
    def lookback(self) -> int:
        value = int(getattr(self.settings, "digest_lookback", DEFAULT_LOOKBACK) or 0)
        return max(0, min(30, value))

    def _local_now(self) -> datetime:
        moment = self._now()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=self.tz)
        return moment.astimezone(self.tz)

    def next_run(self, now: datetime | None = None) -> datetime:
        """下一次本地 ``hour:minute``；严格晚于 now。"""
        moment = now or self._local_now()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=self.tz)
        moment = moment.astimezone(self.tz)
        candidate = moment.replace(
            hour=self.hour, minute=self.minute, second=0, microsecond=0
        )
        if candidate <= moment:
            candidate += timedelta(days=1)
        return candidate

    def catch_up_days(self, now: datetime | None = None) -> list[date]:
        """要补跑的日期，升序，永远不含当天。"""
        today = (now or self._local_now()).astimezone(self.tz).date()
        return [
            today - timedelta(days=offset)
            for offset in range(self.lookback, 0, -1)
        ]

    # ---------- 生命周期 ----------

    async def start(self) -> None:
        if not getattr(self.settings, "digest_enabled", True):
            return
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._loop(), name="memory_person.digest")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - 退出时不再抛给宿主
            self.logger.exception("memory digest scheduler stopped with error")

    # ---------- 运行 ----------

    async def _loop(self) -> None:
        await self._wait_for_provider()
        try:
            await self.run_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 后台任务不能静默死掉
            self.logger.exception("memory digest initial run failed")
        while True:
            now = self._local_now()
            delay = (self.next_run(now) - now).total_seconds()
            await asyncio.sleep(max(1.0, delay))
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                self.logger.exception("memory digest scheduled run failed")

    async def _wait_for_provider(self) -> None:
        """启动补跑前等宿主的 provider 注册好。

        AstrBot 启动时插件任务可能比 provider 实例早几百毫秒开跑，那段时间
        解析不到模型，整批复核都会失败一次。等不到就照常开跑，LLMClient 自己
        还会退避重试。
        """
        llm = getattr(self.runner, "llm", None)
        waiter = getattr(llm, "wait_ready", None)
        if not callable(waiter):
            return
        timeout = float(getattr(self.settings, "provider_wait_seconds", 60) or 0)
        if timeout <= 0:
            return
        ready = await waiter(timeout=timeout)
        if not ready:
            self.logger.warning(
                "memory_person: 等待 provider 就绪超时（%ss），仍继续启动补跑，失败会退避重试",
                int(timeout),
            )

    async def run_once(self, *, catch_up: bool = True) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if catch_up:
            results.extend(await self.catch_up())
        results.extend(await self.runner.dedupe_pass())
        results.extend(await self.runner.review_pass())
        return results

    async def catch_up(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for day in self.catch_up_days():
            results.extend(await self.runner.run_day(day))
        return results

    async def run_day(self, day: date, *, force: bool = False) -> list[dict[str, Any]]:
        return await self.runner.run_day(day, force=force)
