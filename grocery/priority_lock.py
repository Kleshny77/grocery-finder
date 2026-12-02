"""Selected shopping reads precede queued discovery; running work is not interrupted."""
import asyncio
from contextlib import asynccontextmanager

class PriorityLock:
    def __init__(self):self.condition=asyncio.Condition();self.waiting=[];self.busy=False;self.sequence=0
    @property
    def has_waiters(self):return bool(self.waiting)
    async def acquire(self,priority=10):
        async with self.condition:
            self.sequence+=1;ticket=(priority,self.sequence);self.waiting.append(ticket)
            try:
                await self.condition.wait_for(lambda:not self.busy and min(self.waiting)==ticket)
                self.busy=True
            finally:
                self.waiting.remove(ticket);self.condition.notify_all()
    async def release(self):
        async with self.condition:self.busy=False;self.condition.notify_all()
    async def __aenter__(self):await self.acquire();return self
    async def __aexit__(self,*args):await self.release()
    @asynccontextmanager
    async def priority(self,value):
        await self.acquire(value)
        try:yield self
        finally:await self.release()
