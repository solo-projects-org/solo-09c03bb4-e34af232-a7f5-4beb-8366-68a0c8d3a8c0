"""应用级查询并发闸门。

上下界查询（/bounds）与见证表查询（/table）是两种“求解型查询”，它们
在同一进程实例内共用同一个并发上限；达到上限后新查询排队，先到先得。

设计要点：

- 闸门只约束查询，不约束补报/换表：补报走普通写事务，不必获取查询名额，
  因此即使还有查询在排队，合法补报也能在正运行的查询结束前入库。
- 取得名额后**先**读取已生效数据的快照，**再**求解；整份答复（上下界、
  见证表、verified_value 等）只基于这一份快照。排队中的查询在拿到名额前
  不读取任何数据，轮到它时才会看到彼时已生效的数据。
- 求解在闸门自建的线程池中执行，不占用 FastAPI/AnyIO 的公共线程池，
  避免排队查询挤占补报所需的线程。
- 无论求解成功、返回业务错误（如不可行 409），还是发生未预期异常，
  名额都在 finally 路径归还；请求被取消时，名额要等实际求解线程结束后
  才归还，避免“看似空闲”导致并发超过上限。
"""
from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

ENV_QUERY_CONCURRENCY = "QUERY_CONCURRENCY"
DEFAULT_QUERY_CONCURRENCY = 2

T = TypeVar("T")


def query_concurrency_from_env() -> int:
    """读取 QUERY_CONCURRENCY；未设置用默认值，非法值启动即报错。"""
    raw = os.environ.get(ENV_QUERY_CONCURRENCY)
    if raw is None or not raw.strip():
        return DEFAULT_QUERY_CONCURRENCY
    try:
        limit = int(raw.strip())
    except ValueError:
        raise RuntimeError(
            f"{ENV_QUERY_CONCURRENCY}={raw!r} 不是整数") from None
    if limit < 1:
        raise RuntimeError(
            f"{ENV_QUERY_CONCURRENCY}={limit} 必须 >= 1")
    return limit


class QueryGate:
    """查询并发闸门：FIFO 排队、自建求解线程池、可观测统计。"""

    def __init__(self, limit: int):
        if limit < 1:
            raise ValueError("查询并发上限必须 >= 1")
        self._limit = limit
        self._sem = asyncio.Semaphore(limit)
        self._pool = ThreadPoolExecutor(max_workers=limit,
                                        thread_name_prefix="query-solve")
        self._mu = threading.Lock()
        self._active = 0
        self._waiting = 0
        self._max_active = 0
        self._served = 0

    @property
    def limit(self) -> int:
        return self._limit

    async def run(self, fn: Callable[..., T], *args: Any) -> T:
        """获取名额 → 在线程池中执行 fn → 归还名额。

        排队发生在此处（await 信号量）；fn 内应先读快照再求解。
        """
        await self._acquire_slot()
        loop = asyncio.get_running_loop()
        try:
            fut = loop.run_in_executor(self._pool, fn, *args)
        except BaseException:
            self._release_slot(served=False)
            raise
        try:
            result = await asyncio.shield(fut)
        except asyncio.CancelledError:
            # 请求被取消，但求解线程仍在跑：等它真正结束后再归还名额，
            # 否则会立刻放行新查询，实际并发超过上限。
            fut.add_done_callback(
                lambda _f: self._release_slot(served=False))
            raise
        except BaseException:
            self._release_slot(served=False)
            raise
        self._release_slot(served=True)
        return result

    async def _acquire_slot(self) -> None:
        with self._mu:
            self._waiting += 1
        try:
            await self._sem.acquire()
        except BaseException:
            with self._mu:
                self._waiting -= 1
            raise
        with self._mu:
            self._waiting -= 1
            self._active += 1
            if self._active > self._max_active:
                self._max_active = self._active

    def _release_slot(self, served: bool) -> None:
        with self._mu:
            self._active -= 1
            if served:
                self._served += 1
        self._sem.release()

    def stats(self) -> dict:
        with self._mu:
            return {"limit": self._limit, "active": self._active,
                    "waiting": self._waiting, "max_active": self._max_active,
                    "served": self._served}

    def shutdown(self) -> None:
        # 正常情况下所有请求已结束；wait=True 确保在跑的求解线程收尾。
        self._pool.shutdown(wait=True)
