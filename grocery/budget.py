"""Per-job request budget shared by child coroutines; no background monitoring."""
from contextvars import ContextVar
from dataclasses import dataclass
import httpx


class BudgetExceeded(Exception):pass


@dataclass
class Budget:
    limit:int
    used:int=0
    exhausted:bool=False
    parent: "Budget | None" = None
    reserved: int = 0
    guaranteed: int = 0

    def remaining(self):
        own = max(0, self.limit - self.used - self.reserved)
        if self.parent is None:
            return own
        return min(own, self.parent.remaining() + self.guaranteed)

    def reserve(self, count):
        # Keep half the shared budget immediately available for larger catalogs.
        quota = (self.limit - self.used - self.reserved) // (2 * count)
        self.reserved += quota * count
        return [Budget(self.limit, parent=self, guaranteed=quota) for _ in range(count)]

    def release(self):
        if self.parent is not None:
            self.parent.reserved -= self.guaranteed
            self.guaranteed = 0

    def consume(self):
        if self.used>=self.limit:
            self.exhausted=True
            raise BudgetExceeded('Лимит запросов каталога исчерпан')
        if self.reserved and self.used >= self.limit - self.reserved:
            raise BudgetExceeded('Лимит зарезервирован для других сетей')
        if self.parent is not None:
            redeemed = self.guaranteed > 0
            if redeemed:
                self.guaranteed -= 1
                self.parent.reserved -= 1
            try:
                self.parent.consume()
            except BudgetExceeded:
                if redeemed:
                    self.guaranteed += 1
                    self.parent.reserved += 1
                raise
        self.used+=1


current_budget=ContextVar('grocery_request_budget',default=None)
source_deadline=ContextVar('grocery_source_deadline',default=None)

def consume():
    budget=current_budget.get()
    if budget:
        budget.consume()
        from .progress import current_progress
        progress=current_progress.get()
        if progress is not None:
            job = budget
            while job.parent is not None:
                job = job.parent
            progress.update(requests_used=job.used,request_limit=job.limit)


async def before_request(request):consume()


class BudgetClient(httpx.AsyncClient):
    def __init__(self,*args,**kwargs):
        hooks=dict(kwargs.pop('event_hooks',{}) or {})
        hooks['request']=[before_request,*hooks.get('request',[])]
        super().__init__(*args,event_hooks=hooks,**kwargs)
