"""Per-job progress; concurrent jobs never share retailer status or prices."""
from contextvars import ContextVar

current_progress = ContextVar('grocery_progress', default=None)
save_progress = ContextVar('grocery_save_progress', default=None)
current_job_id = ContextVar('grocery_job_id', default=None)
