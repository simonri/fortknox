"""Imports every module's background jobs, so the worker and the scheduler register their actors and crons.

A module with jobs adds `from api.<module> import jobs as _<module>_jobs  # noqa: F401` here.
"""

from api.events import jobs as _events_jobs  # noqa: F401
from api.idempotency import jobs as _idempotency_jobs  # noqa: F401
from api.webhooks import jobs as _webhooks_jobs  # noqa: F401
