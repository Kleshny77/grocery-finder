"""Access pauses for the Magnit catalogue."""

from .publisher_backoff import publisher_retry_after, record_publisher_access_failure


def magnit_retry_after(runtime):
    return publisher_retry_after(runtime, 'magnit')


def record_magnit_access_failure(runtime, error):
    return record_publisher_access_failure(runtime, 'magnit', error)
