"""One headless catalog worker across the API and independent scheduled processes."""
import asyncio
import fcntl
import os
import time
from contextlib import AsyncExitStack, asynccontextmanager
from .progress import current_progress


def add_worker_time(field, since):
    if (progress := current_progress.get()) is not None:
        progress[field] = round(progress.get(field, 0) + time.monotonic() - since, 3)


@asynccontextmanager
async def catalog_slot(runtime, process_lock=None):
    path=runtime/'catalog-worker.lock'
    start=time.monotonic()
    async with AsyncExitStack() as stack:
        if process_lock is not None:
            await stack.enter_async_context(process_lock)
        fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);break
                except BlockingIOError:await asyncio.sleep(.1)
            add_worker_time('worker_queue_seconds', start)
            yield
        finally:
            fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)
