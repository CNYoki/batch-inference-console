"""Worker 进程入口：领取任务、并行执行、心跳与租约回收。

启动：  python -m app.worker.main
可以起多个进程/多台机器，通过 Redis 队列自动分摊任务。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import time
import uuid

from ..config import settings
from ..db import engine, session_scope
from ..models import JobStatus
from ..services import billing
from ..services.fair_queue import compute_shares, job_owners, rebalance
from ..services.model_limits import job_limit_for, job_model_names
from ..services.orphans import recover_orphans
from ..services.pins import pinned_models, requeue_preempted
from ..services.queue import CLAIM_BLOCKED, CLAIM_OK, queue
from ..services.retention import sweep
from ..services.settings_store import read_runtime
from ..services.storage import backfill_result_sizes
from .runner import JobRunner

log = logging.getLogger("worker")

IDLE_SLEEP = 1.0        # 队列为空时的轮询间隔
HEARTBEAT_SECONDS = 10.0
REAP_SECONDS = 30.0
# 心跳停了这么久就从看板上删掉。要明显长于看板的「心跳超时」判定（45s），
# 让崩溃的 worker 先以超时状态露个面，方便发现问题
DEAD_WORKER_SECONDS = 600.0
RETENTION_SECONDS = 3600.0   # 保留期清理的扫描间隔
BILLING_SWEEP_SECONDS = 30.0  # 计费补扣巡检间隔
FAIR_BALANCE_SECONDS = 5.0    # 普惠队列模式下检查配额、让出超额任务的间隔
# 领任务时每次看队列里多少个、最多往后看多少个。前面的都被单模型上限挡住时往后找
CLAIM_PAGE = 100
CLAIM_SCAN_MAX = 2000


class Worker:
    def __init__(self) -> None:
        self.id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.max_jobs = settings.worker_max_concurrent_jobs
        self.running: dict[str, asyncio.Task] = {}
        self._shutdown = asyncio.Event()
        # 收到退出信号后进入收尾状态：不再领新任务，但把手上的跑完
        self._draining = False

    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        if not await queue.ping():
            raise SystemExit(f"无法连接 Redis: {settings.redis_url}")

        log.info("worker %s 启动，最大并行任务数 %d", self.id, self.max_jobs)

        # 补齐历史任务的结果体积（幂等，补完就不会再扫到）
        try:
            async with session_scope() as db:
                await backfill_result_sizes(db)
        except Exception as exc:  # noqa: BLE001 — 补数据失败不该挡住 worker 启动
            log.warning("补齐历史结果体积失败: %s", exc)
        # 心跳单独拿出来：收尾期间必须继续上报，否则看板会把一个
        # 正在正常跑任务的 worker 显示成「心跳超时」
        heartbeat = asyncio.create_task(self._heartbeat_loop())
        background = [
            asyncio.create_task(self._reaper_loop()),
            asyncio.create_task(self._retention_loop()),
            asyncio.create_task(self._billing_loop()),
            asyncio.create_task(self._fair_loop()),
        ]
        try:
            await self._claim_loop()
        finally:
            # 这两个循环会产生新工作，退出时立刻停掉
            for t in background:
                t.cancel()
            self._draining = True
            await self._drain()
            # 手上的任务都跑完了，这时才停心跳并注销自己
            heartbeat.cancel()
            await queue.drop_worker(self.id)
            await queue.close()
            await engine.dispose()
            log.info("worker %s 已退出", self.id)

    def request_shutdown(self) -> None:
        if not self._shutdown.is_set():
            log.info("收到退出信号，停止领取新任务，等待在跑任务收尾……")
            self._shutdown.set()
            self._draining = True

    # ------------------------------------------------------------------ #
    async def _claim_loop(self) -> None:
        while not self._shutdown.is_set():
            if len(self.running) >= self.max_jobs:
                await self._wait_any(timeout=IDLE_SLEEP)
                continue
            try:
                job_id = await self._claim()
            except Exception as exc:  # noqa: BLE001 — Redis 抖动时退避重试
                log.warning("领取任务失败: %s", exc)
                await asyncio.sleep(2.0)
                continue

            if job_id is None:
                await asyncio.sleep(IDLE_SLEEP)
                continue

            log.info("领取任务 %s", job_id)
            task = asyncio.create_task(self._run_job(job_id))
            self.running[job_id] = task

    async def _claim(self) -> str | None:
        """按优先级领一个任务。

        所属模型同时在跑的任务数已到上限的先跳过、往后找，
        免得一个被限流的模型把整条队列堵死。
        模型被置顶任务占着的，只领置顶任务本身。
        """
        first = await queue.peek(0, CLAIM_PAGE)
        if not first:
            return None
        async with session_scope() as db:
            runtime = await read_runtime(db)
            pins = await pinned_models(db)
        rules: list[dict] = runtime.get("model_job_limits") or []
        if runtime.get("fair_queue_enabled"):
            return await self._claim_fair(first, rules, pins)

        blocked: set[str] = set()
        for offset in range(0, CLAIM_SCAN_MAX, CLAIM_PAGE):
            candidates = first if offset == 0 else await queue.peek(offset, CLAIM_PAGE)
            if not candidates:
                return None
            async with session_scope() as db:
                models = await job_model_names(db, candidates)
            for job_id in candidates:
                model = models.get(job_id, "")
                if model in blocked:
                    continue
                if model in pins and job_id not in pins[model]:
                    continue
                result = await queue.claim_job(job_id, self.id, model, job_limit_for(model, rules))
                if result == CLAIM_OK:
                    return job_id
                if result == CLAIM_BLOCKED:
                    blocked.add(model)
        return None

    async def _peek_all(self, first: list[str]) -> list[str]:
        candidates = list(first)
        while len(candidates) < CLAIM_SCAN_MAX and len(candidates) % CLAIM_PAGE == 0:
            page = await queue.peek(len(candidates), CLAIM_PAGE)
            if not page:
                break
            candidates.extend(page)
        return candidates

    async def _claim_fair(
        self, first: list[str], rules: list[dict], pins: dict[str, set[str]],
    ) -> str | None:
        """普惠队列模式：按队列先后找，参与均分的模型只领还没用满配额的用户的任务（规则见 fair_queue）。

        多个 worker 同时领时各自看到的在跑数可能差一个，单模型上限仍由领取脚本原子地把关，
        多领的会在下一轮巡检时被要求让出。
        """
        candidates = await self._peek_all(first)
        async with session_scope() as db:
            shares, owners = await compute_shares(db, queue, candidates, rules, pins)

        blocked: set[str] = set()
        for job_id in candidates:
            owner = owners.get(job_id)
            model = owner.model if owner else ""
            if model in blocked:
                continue
            if model in pins and job_id not in pins[model]:
                continue
            share = shares.get(model)
            if share is not None and owner is not None and not share.can_claim(owner.user_id):
                continue
            result = await queue.claim_job(job_id, self.id, model, job_limit_for(model, rules))
            if result == CLAIM_OK:
                return job_id
            if result == CLAIM_BLOCKED:
                blocked.add(model)
        return None

    async def _run_job(self, job_id: str) -> None:
        status: JobStatus | None = None
        try:
            status = await JobRunner(job_id, self.id).run()
        except Exception:
            log.exception("任务 %s 执行失败", job_id)
        finally:
            self.running.pop(job_id, None)
            try:
                await queue.release(job_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("释放任务 %s 租约失败: %s", job_id, exc)
            try:
                # 普惠队列模式排先后要用：这个用户在这个模型上最近一次有任务停下的时间
                async with session_scope() as db:
                    owner = (await job_owners(db, [job_id])).get(job_id)
                if owner and owner.model:
                    await queue.mark_fair_stop(owner.model, owner.user_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("记录任务 %s 停止时间失败: %s", job_id, exc)
        if status == JobStatus.queued:
            # 让给了置顶任务。必须在释放租约之后再入队：
            # 先入队的话别的 worker 可能立刻领走，再被这边的释放把租约删掉
            try:
                async with session_scope() as db:
                    await requeue_preempted(db, queue, job_id)
            except Exception:
                # 入队失败时任务在库里是 queued、却不在队列里；管理员在队列页能看到并处理
                log.exception("任务 %s 放回队列失败", job_id)

    async def _wait_any(self, timeout: float) -> None:
        if not self.running:
            await asyncio.sleep(timeout)
            return
        await asyncio.wait(set(self.running.values()), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)

    async def _drain(self) -> None:
        if not self.running:
            return
        log.info("等待 %d 个在跑任务结束……", len(self.running))
        await asyncio.gather(*self.running.values(), return_exceptions=True)

    # ------------------------------------------------------------------ #
    async def _heartbeat_loop(self) -> None:
        while True:
            try:
                await queue.heartbeat(
                    self.id,
                    json.dumps({
                        "ts": time.time(),
                        "jobs": list(self.running.keys()),
                        "capacity": self.max_jobs,
                        "draining": self._draining,
                        # 用于发现「多个部署共用一个队列但各自的数据目录不同」——
                        # 那种情况下任务会被错误的 worker 领走，输入文件自然找不到
                        "data_dir": str(settings.data_dir),
                    }),
                )
                for job_id in list(self.running.keys()):
                    await queue.renew_lease(job_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("心跳失败: %s", exc)
            await asyncio.sleep(HEARTBEAT_SECONDS)

    async def _retention_loop(self) -> None:
        """按保留期清理终态任务的文件。

        用 Redis 锁保证多 worker 时同一轮只有一个在扫；锁的 TTL 略小于扫描间隔，
        这样即使持有者崩溃，下一轮也能正常接手。
        """
        # 启动后先等一会儿，避开进程刚起来时的冷启动高峰
        await asyncio.sleep(60)
        while True:
            try:
                if await queue.acquire_lock("retention", ttl=int(RETENTION_SECONDS) - 60):
                    async with session_scope() as db:
                        result = await sweep(db)
                    if result.get("purged"):
                        log.info(
                            "保留期清理完成：%d 个任务，释放 %.1f MB",
                            result["purged"], result["freed_bytes"] / 1024 / 1024,
                        )
            except Exception as exc:  # noqa: BLE001 — 清理失败不能影响任务执行
                log.warning("保留期清理失败: %s", exc)
            await asyncio.sleep(RETENTION_SECONDS)

    async def _billing_loop(self) -> None:
        """个人网关合并计费的补扣：重发失败过的临时错误，补切没在运行的任务的差额。

        运行中的任务由各自的 runner 定期扣费，这里只兜底。同一时刻只让一个 worker 扫，
        就算两个同时扫也不会重复扣：切记录有乐观锁，发送前要先认领。
        """
        while True:
            await asyncio.sleep(BILLING_SWEEP_SECONDS)
            try:
                if await queue.acquire_lock("billing", ttl=int(BILLING_SWEEP_SECONDS) - 5):
                    result = await billing.sweep()
                    if result["cut"] or result["sent"]:
                        log.info("计费巡检：补切 %d 笔，发送 %d 笔", result["cut"], result["sent"])
            except Exception as exc:  # noqa: BLE001 — 计费巡检失败不能影响任务执行
                log.warning("计费巡检失败: %s", exc)

    async def _fair_loop(self) -> None:
        """普惠队列模式：定期让超出配额的运行中任务让出名额。同一时刻只让一个 worker 扫。"""
        while True:
            await asyncio.sleep(FAIR_BALANCE_SECONDS)
            try:
                async with session_scope() as db:
                    runtime = await read_runtime(db)
                    if not runtime.get("fair_queue_enabled"):
                        continue
                    if not await queue.acquire_lock("fair", ttl=int(FAIR_BALANCE_SECONDS) - 1):
                        continue
                    queued = await self._peek_all(await queue.peek(0, CLAIM_PAGE))
                    if queued:
                        await rebalance(
                            db, queue, queued, runtime.get("model_job_limits") or [],
                            await pinned_models(db),
                        )
            except Exception as exc:  # noqa: BLE001 — 巡检失败不能影响任务执行
                log.warning("普惠队列巡检失败: %s", exc)

    async def _reaper_loop(self) -> None:
        """回收租约过期的任务、库里运行中却无人持有的任务，并清掉心跳早已停止的 worker 记录。"""
        while True:
            await asyncio.sleep(REAP_SECONDS)
            try:
                revived = await queue.reap_expired()
                if revived:
                    log.warning("回收超时任务并重新入队: %s", revived)
            except Exception as exc:  # noqa: BLE001
                log.warning("租约回收失败: %s", exc)
            try:
                if await queue.acquire_lock("orphans", ttl=int(REAP_SECONDS) - 5):
                    async with session_scope() as db:
                        recovered = await recover_orphans(
                            db, queue, grace_seconds=3 * settings.job_lease_seconds,
                        )
                    if recovered:
                        log.warning("回收库里运行中、但无人持有的任务: %s", recovered)
            except Exception as exc:  # noqa: BLE001
                log.warning("回收无人持有的任务失败: %s", exc)
            try:
                purged = await queue.purge_dead_workers(DEAD_WORKER_SECONDS)
                if purged:
                    log.info("清理已失联的 worker 记录: %s", purged)
            except Exception as exc:  # noqa: BLE001
                log.warning("清理失联 worker 失败: %s", exc)


def main() -> None:
    logging.basicConfig(
        level=logging.DEBUG if settings.debug else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    worker = Worker()

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            # Windows 的事件循环不支持信号处理器
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, worker.request_shutdown)
        await worker.start()

    asyncio.run(_run())


if __name__ == "__main__":
    main()
