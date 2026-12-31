"""The handful of product events Arkiv is measured on (port of src/lib/arkiv/events.ts). Never raises, never blocks:
without a PostHog token it is a no-op, and a capture failure is swallowed."""

from collections.abc import Mapping
from typing import Any, Literal

from api.common.analytics.posthog_server import get_posthog_server

type ArkivEvent = Literal["arkiv_document_landed", "arkiv_question_answered", "arkiv_document_asked", "arkiv_missing_resolved", "arkiv_searched"]


def capture_arkiv_event(event: ArkivEvent, properties: Mapping[str, Any]) -> None:
  """`properties`: `companyId`, optional `userId`, and the event's own properties."""
  try:
    posthog = get_posthog_server()
    if posthog is None:
      return
    company_id = str(properties["companyId"])
    user_id = properties.get("userId")
    posthog.capture(
      event,
      # A person when one acted, else the company itself: an agent or a cron has no person.
      distinct_id=str(user_id) if user_id else f"company:{company_id}",
      properties={**{k: v for k, v in properties.items() if k not in ("companyId", "userId")}, "company_id": company_id},
      groups={"company": company_id},
    )
  except Exception:
    pass  # Analytics never gets to break the pipeline.
