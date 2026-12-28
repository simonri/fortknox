"""Port of src/lib/collections/__tests__/reminder-guard.test.ts."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.collections_reminder_guard import ReminderExclusions, is_reminder_excluded, load_reminder_exclusions
from api.invoices.collections_rows import insert_row
from api.models.platform import CollectionCase
from api.models.user import User
from api.tests.invoicing.collections_world import OPENED_AT, insert_connection
from api.tests.invoicing.conftest import insert_invoice
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_case(session: AsyncSession, company: UUID, user: UUID, connection: str, *, is_open: bool) -> dict[str, Any]:
  invoice = await insert_invoice(session, company, user, status="sent", invoice_number="1042", total=1000, remaining_amount=1000)
  closed = {} if is_open else {"stage": "closed_paid", "close_reason": "paid", "closed_at": OPENED_AT}
  await insert_row(
    session,
    CollectionCase,
    {
      "company_id": str(company),
      "invoice_id": str(invoice),
      "connection_id": connection,
      "origin": "handover",
      "start_step": "reminder",
      "submission_status": "registered",
      "provider_case_ref": f"ref-{uuid4()}",
      "stage": "reminder",
      "claim_amount": 1000,
      "bank_check": {"outcome": "pass"},
      "is_open": is_open,
      **closed,
    },
  )
  return {"id": invoice, "company_id": company}


async def test_excludes_every_invoice_of_a_company_with_an_active_connection_and_each_invoice_with_an_open_case(session: AsyncSession, user: User) -> None:
  active, case_only, free = [await make_company(session, user, name=name) for name in ("Aktiv AB", "Bara Ärende AB", "Fri AB")]
  await insert_connection(session, active, user.id)
  with_case, closed_case = [
    await insert_case(session, company, user.id, await insert_connection(session, company, user.id), is_open=is_open)
    for company, is_open in ((case_only, True), (free, False))
  ]
  # A case opens on an active connection only; these stopped being active since.
  await session.execute(text("UPDATE collection_connections SET state = 'needs_setup' WHERE company_id = ANY(:c)"), {"c": [case_only, free]})
  others = [{"id": uuid4(), "company_id": company} for company in (active, case_only)]
  exclusions = await load_reminder_exclusions(session, [with_case, closed_case, *others])
  assert is_reminder_excluded(exclusions, others[0])
  assert is_reminder_excluded(exclusions, with_case)
  assert not is_reminder_excluded(exclusions, others[1])
  assert not is_reminder_excluded(exclusions, closed_case)


async def test_reads_nothing_for_no_candidates_and_raises_when_it_cannot_tell(session: AsyncSession, company: UUID) -> None:
  assert await load_reminder_exclusions(session, []) == ReminderExclusions()
  await session.execute(text("ALTER TABLE collection_cases RENAME TO collection_cases_gone"))
  with pytest.raises(Exception, match="does not exist"):
    await load_reminder_exclusions(session, [{"id": uuid4(), "company_id": company}])
