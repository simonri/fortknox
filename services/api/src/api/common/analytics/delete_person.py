"""Erase a deleted account's person at PostHog (src/lib/analytics/delete-person.ts, platform.api.09).

Stub until platform ports it (docs/port/manifest/stubs/auth.csv). The real port never raises: account deletion must
not depend on a third party answering.
"""

from typing import Literal

from api.common.port_stub import PortStub

type DeletePersonOutcome = Literal["deleted", "skipped", "failed"]


async def delete_posthog_person(distinct_id: str) -> DeletePersonOutcome:
  raise PortStub("src/lib/analytics/delete-person.ts:deletePostHogPerson")
