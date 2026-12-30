"""Bounded media work, isolated from asyncio's default executor."""
import asyncio
from concurrent.futures import ThreadPoolExecutor


class MediaExecutor:
    def __init__(self, concurrency=4):
        self.concurrency = max(1, concurrency)
        self.pool = ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="media")
        self.gate = asyncio.Semaphore(self.concurrency)
        self.active = self.waiting = self.peak = self.completed = self.failed = 0

    async def run(self, fn, *args):
        self.waiting += 1
        acquired = False
        try:
            await self.gate.acquire()
            acquired = True
        finally:
            self.waiting -= 1
        if not acquired:
            return
        self.active += 1
        self.peak = max(self.peak, self.active)
        future = asyncio.get_running_loop().run_in_executor(self.pool, fn, *args)
        try:
            try:
                result = await asyncio.shield(future)
            except asyncio.CancelledError:
                # A cancelled HTTP request does not terminate its subprocess. Keep
                # the slot until the subprocess really exits (or its timeout fires).
                await asyncio.shield(future)
                raise
            self.completed += 1
            return result
        except Exception:
            self.failed += 1
            raise
        finally:
            self.active -= 1
            self.gate.release()

    def metrics(self):
        return {"limit": self.concurrency, "active": self.active, "waiting": self.waiting,
                "peak": self.peak, "completed": self.completed, "failed": self.failed}

    def close(self):
        self.pool.shutdown(wait=True)
