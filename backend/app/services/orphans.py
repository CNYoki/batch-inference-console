"""回收「库里是运行中、但没有任何 worker 持有」的任务。

worker 跑任务出了异常时会先把任务落成失败、再释放租约；要是落库那一步本身也失败了
（例如数据库短暂不可用），租约照样会被释放，任务就在库里停在 running，
Redis 里既没有租约也不在队列中 —— 租约回收看不到它，持有它的 worker 也还活着，
暂停/取消信号没人响应，任务就永远卡住了。这里把这类任务找出来放回队列，
期间用户发过暂停/取消的，按用户的意思落状态。
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Job, JobStatus
from .pins import enqueue_job
from .queue import JobQueue

log = logging.getLogger(__name__)


async def recover_orphans(db: AsyncSession, queue: JobQueue, grace_seconds: float) -> list[str]:
    """返回被处理的任务 id。

    只看 grace_seconds 内没写过库的任务：运行中的任务每隔几秒就会回写进度，
    宽限期用来避开「刚领到、或刚结束」时库和 Redis 短暂对不上的窗口。
    """
    cutoff = datetime.now(UTC) - timedelta(seconds=grace_seconds)
    candidates = (
        await db.execute(
            select(Job).where(Job.status == JobStatus.running, Job.updated_at < cutoff)
        )
    ).scalars().all()

    recovered: list[str] = []
    for job in candidates:
        if await queue.has_lease(job.id) or await queue.is_queued(job.id):
            continue
        signal = await queue.get_signal(job.id)
        job.worker_id = None
        job.close_run_segment()
        if signal == "cancel":
            job.status = JobStatus.canceled
            job.finished_at = datetime.now(UTC)
            job.pinned = False
        elif signal == "pause":
            job.status = JobStatus.paused
        else:
            job.status = JobStatus.queued
        await db.commit()
        await queue.clear_signal(job.id)
        if job.status == JobStatus.queued:
            await enqueue_job(queue, job, keep_position=True)
        log.warning("回收无人持有的运行中任务 %s → %s", job.id, job.status.value)
        recovered.append(job.id)
    return recovered
