"""Whether the attest policy holds a supplier invoice back from payment, read once for a list of one company's invoices:
port of src/lib/supplier-invoices/attest-hold.ts.

A failed read answers "not held" and logs it: a list a person looks at still shows, and every payment path reads the
policy again and refuses on its own. With `strict` it raises instead, for a door whose answer is the population itself: an
agent told that a held invoice waits to be paid acts on it.
"""

from collections.abc import Callable, Mapping
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.supplier_invoices.attest_policy import payment_waits_for_attest
from api.supplier_invoices.attest_policy_read import load_accounting_method, load_attest_policy

log = structlog.get_logger("supplier-invoices/attest-hold")

type AttestHold = Callable[[Mapping[str, Any]], bool]


async def read_attest_hold(session: AsyncSession, company_id: UUID | str, *, strict: bool = False) -> AttestHold:
  """The rule over an invoice's facts (attest_policy_read.invoice_facts)."""
  try:
    policy = await load_attest_policy(session, company_id)
    accounting_method = await load_accounting_method(session, company_id)
  except Exception as error:
    if strict:
      raise
    log.warning("attest policy read for a supplier invoice list failed", company_id=str(company_id), error=str(error))
    return lambda _invoice: False
  return lambda invoice: payment_waits_for_attest(policy, accounting_method, invoice)
