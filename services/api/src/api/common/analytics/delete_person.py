"""Erase a deleted account's person at PostHog (port of lib/analytics/delete-person.ts)."""

from collections.abc import Awaitable, Callable
from typing import Literal
from urllib.parse import quote

import httpx

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.analytics.enabled import is_analytics_enabled
from api.common.fetch import FetchInit
from api.common.js_json import js_stringify
from api.common.logger import create_logger
from api.settings import settings

log = create_logger("analytics.delete-person")

DEFAULT_APP_HOST = "https://eu.posthog.com"
"""PostHog's app host (the REST API), not the ingestion host: EU cloud unless set."""
TIMEOUT_MS = 5_000

DeletePersonOutcome = Literal["deleted", "skipped", "failed"]
Fetch = Callable[[str, FetchInit], Awaitable[httpx.Response]]


async def delete_posthog_person(distinct_id: str, fetch_impl: Fetch | None = None) -> DeletePersonOutcome:
  """The person, their events and their session recordings (persons/bulk_delete with delete_events and
  delete_recordings). PostHog queues the deletion and finishes it asynchronously.

  Needs a personal API key with person:write (POSTHOG_PERSONAL_API_KEY) and the project id (POSTHOG_PROJECT_ID);
  POSTHOG_APP_HOST overrides the EU default. Without them it logs a warning and answers 'skipped'. It never raises:
  account deletion must not depend on a third party answering. The distinct id is the user id, the one the web app
  identifies with.
  """
  if not is_analytics_enabled():
    return "skipped"
  api_key = settings.POSTHOG_PERSONAL_API_KEY
  project_id = settings.POSTHOG_PROJECT_ID
  if not api_key or not project_id:
    log.warn("PostHog person not deleted: POSTHOG_PERSONAL_API_KEY or POSTHOG_PROJECT_ID is unset", {"distinctId": distinct_id})
    return "skipped"
  host = (settings.POSTHOG_APP_HOST or DEFAULT_APP_HOST).rstrip("/")
  do_fetch = fetch_impl or fetch_module.fetch
  try:
    res = await do_fetch(
      f"{host}/api/projects/{quote(project_id, safe="-_.!~*'()")}/persons/bulk_delete/",
      {
        "method": "POST",
        "headers": {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        "body": js_stringify({"distinct_ids": [distinct_id], "delete_events": True, "delete_recordings": True}),
        "signal": AbortSignal.timeout(TIMEOUT_MS),
      },
    )
    await res.aclose()
    if not res.is_success:
      log.error("PostHog person deletion refused", {"distinctId": distinct_id, "status": res.status_code})
      return "failed"
    return "deleted"
  except Exception as err:
    log.error("PostHog person deletion failed", {"distinctId": distinct_id, "err": err})  # noqa: TRY400 (create_logger)
    return "failed"
