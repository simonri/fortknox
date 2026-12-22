"""Port of src/lib/customers/__tests__/address-state.test.ts: the state or province of a US or Canadian customer
(customers.address_state), taken by the register's one rule set, trimmed, and blank stored as none."""

from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas.parties import CreateCustomerSchema, UpdateCustomerSchema
from api.common.zod import parse, safe_parse, zod_output
from api.customers.commands import create_customer, update_customer
from api.models.user import User
from api.tests.parties.conftest import insert_customer, row
from sqlalchemy.ext.asyncio import AsyncSession

US_CUSTOMER = {
  "name": "Example Corp",
  "customer_type": "non_eu_business",
  "address_line1": "100 Example Ave",
  "postal_code": "98006",
  "city": "Bellevue",
  "country": "US",
  "default_payment_terms": 30,
}


def create_input(address_state: str) -> dict[str, Any]:
  return zod_output(parse(CreateCustomerSchema, {**US_CUSTOMER, "address_state": address_state}))


def update_input(address_state: str) -> dict[str, Any]:
  return zod_output(parse(UpdateCustomerSchema, {"address_state": address_state}))


@pytest.fixture
def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))


def test_the_schemas_take_a_state_trimmed_and_refuse_one_longer_than_100_characters() -> None:
  assert create_input(" WA ")["address_state"] == "WA"
  assert update_input("WA") == {"address_state": "WA"}
  assert not safe_parse(UpdateCustomerSchema, {"address_state": "x" * 101}).success


@pytest.mark.asyncio
@pytest.mark.parametrize(("sent", "stored"), [("WA", "WA"), ("", None)])
async def test_create_stores_the_state_and_none_when_it_is_blank(ctx: OperationContext, sent: str, stored: str | None) -> None:
  outcome = await create_customer(ctx, create_input(sent), dry_run=True)
  assert outcome.ok
  assert outcome.preview
  assert outcome.preview["address_state"] == stored


@pytest.mark.asyncio
@pytest.mark.parametrize(("before", "sent", "after"), [(None, "WA", "WA"), ("WA", "", None)], ids=["writes_the_state_sent", "clears_it_with_a_blank"])
async def test_update_writes_or_clears_the_state_and_nothing_else(
  session: AsyncSession, company: UUID, user: User, ctx: OperationContext, before: str | None, sent: str, after: str | None
) -> None:
  # The form sends a blank for a country without states.
  customer = await insert_customer(session, company, user.id, **US_CUSTOMER, address_state=before)
  stored = await row(session, "customers", customer)
  outcome = await update_customer(ctx, str(customer), update_input(sent))
  assert outcome.ok
  now = await row(session, "customers", customer)
  assert now["address_state"] == after
  assert {k for k in now if now[k] != stored[k]} <= {"address_state", "updated_at"}
