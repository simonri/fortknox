"""Ports of the pg suites that pin what the database holds a customer or supplier card to:

- tests/pg/customer-supplier-country-iso.pg.test.ts (2 cases): TestCountryColumns
- tests/pg/customers-individual-no-org-number.pg.test.ts (8 cases): TestCustomersIndividualNoOrgNumber
- tests/pg/person-party-org-number.pg.test.ts (4 cases): TestPersonPartyOrgNumber
- tests/pg/supplier-auto-debit.pg.test.ts (5 cases): TestSupplierAutoDebit

Accounted added customers_individual_no_org_number NOT VALID and validated it in a migration of its own, which skips a
self-hosted database that still holds such a card. Fortknox's schema creates the constraint validated and starts empty,
so that migration has no counterpart: the last case of that suite keeps what the constraint does to such a card, with
VALIDATE CONSTRAINT itself in the migration's place.
"""

import json
from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.pg import Seeded, as_user, refused, scalar, seed_company, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONSTRAINT = "customers_individual_no_org_number"
# Synthetic, Luhn-valid as normalize_org_number requires for the party behind a card; the party stores the 10 digits.
PERSONNUMMER = "900101-1239"
PERSONNUMMER_10 = "9001011239"
ORG_NUMBER = "556430-0142"
SEALED = "ab" * 40


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def insert_customer(session: AsyncSession, c: Seeded, customer_type: str, org_number: str | None, name: str = "Testkund") -> UUID:
  return await scalar(
    session,
    "INSERT INTO customers (user_id, company_id, name, customer_type, org_number) VALUES (:u, :c, :name, :type, :org) RETURNING id",
    u=c.user_id,
    c=c.company_id,
    name=name,
    type=customer_type,
    org=org_number,
  )


async def insert_supplier(session: AsyncSession, c: Seeded, name: str, org_number: str) -> UUID:
  """Returns the party the card was linked to."""
  return await scalar(
    session,
    "INSERT INTO suppliers (company_id, user_id, name, org_number) VALUES (:c, :u, :name, :org) RETURNING party_id",
    c=c.company_id,
    u=c.user_id,
    name=name,
    org=org_number,
  )


class TestCountryColumns:
  async def test_keeps_the_pre_backfill_text_in_country_raw_on_both_tables(self, session: AsyncSession) -> None:
    tables = await session.execute(
      text("""
        SELECT table_name FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name IN ('customers', 'suppliers') AND column_name = 'country_raw' ORDER BY table_name
      """)
    )
    assert tables.scalars().all() == ["customers", "suppliers"]

  async def test_defaults_country_to_the_code_se_on_both_tables(self, session: AsyncSession) -> None:
    defaults = await session.execute(
      text("""
        SELECT column_default FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name IN ('customers', 'suppliers') AND column_name = 'country' ORDER BY table_name
      """)
    )
    assert defaults.scalars().all() == ["'SE'::text", "'SE'::text"]


class TestCustomersIndividualNoOrgNumber:
  async def is_validated(self, session: AsyncSession) -> bool:
    return (
      await session.execute(
        text("SELECT convalidated FROM pg_constraint WHERE conname = :name AND conrelid = 'public.customers'::regclass"), {"name": CONSTRAINT}
      )
    ).scalar_one()

  async def test_is_validated_after_the_migrations(self, session: AsyncSession) -> None:
    assert await self.is_validated(session) is True

  async def test_refuses_an_org_number_on_an_individual_a_personnummer_and_a_company_number_alike(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    for number in (PERSONNUMMER, PERSONNUMMER_10, "199001011239", ORG_NUMBER):
      async with refused(session, CONSTRAINT):
        await insert_customer(session, c, "individual", number)

  async def test_refuses_an_org_number_when_the_type_is_left_to_its_default_which_is_individual(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    async with refused(session, CONSTRAINT):
      await run(
        session, "INSERT INTO customers (user_id, company_id, name, org_number) VALUES (:u, :c, 'Kund AB', :org)", u=c.user_id, c=c.company_id, org=ORG_NUMBER
      )

  async def test_accepts_an_individual_with_no_org_number_null_empty_and_whitespace_all_count_as_none(self, session: AsyncSession) -> None:
    # The write paths trim before they judge the value and can store a blank as it came, so spaces, tabs and line
    # breaks are none here too.
    c = await seed_company(session)
    for none in (None, "", "   ", "\t", " \r\n "):
      assert await insert_customer(session, c, "individual", none)
    # The personnummer itself is welcome where it belongs, sealed.
    await run(
      session,
      "INSERT INTO customers (user_id, company_id, name, customer_type, personal_number) VALUES (:u, :c, 'Anna Andersson', 'individual', :sealed)",
      u=c.user_id,
      c=c.company_id,
      sealed=SEALED,
    )

  async def test_leaves_every_business_type_alone_a_sole_trader_with_a_personnummer_as_org_number_included(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    assert await insert_customer(session, c, "swedish_business", ORG_NUMBER, "Exempel AB")
    assert await insert_customer(session, c, "swedish_business", PERSONNUMMER, "Exempel Enskild Firma")
    assert await insert_customer(session, c, "eu_business", "DE123456789", "Muster GmbH")
    assert await insert_customer(session, c, "non_eu_business", "US-12-3456789", "Example Inc")

  async def test_refuses_an_update_that_puts_an_org_number_on_an_individual(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    card = await insert_customer(session, c, "individual", None)
    async with refused(session, CONSTRAINT):
      await run(session, "UPDATE customers SET org_number = :org WHERE id = :id", id=card, org=PERSONNUMMER)

  async def test_refuses_turning_a_business_into_an_individual_unless_the_same_write_clears_its_org_number(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    card = await insert_customer(session, c, "swedish_business", PERSONNUMMER, "Exempel Enskild Firma")
    async with refused(session, CONSTRAINT):
      await run(session, "UPDATE customers SET customer_type = 'individual' WHERE id = :id", id=card)

    # What the register repair and the customer commands write: the type, the cleared number and the sealed
    # personnummer in one statement.
    await run(session, "UPDATE customers SET customer_type = 'individual', org_number = NULL, personal_number = :sealed WHERE id = :id", id=card, sealed=SEALED)
    row = (await session.execute(text("SELECT customer_type, org_number FROM customers WHERE id = :id"), {"id": card})).one()
    assert tuple(row) == ("individual", None)

  async def test_on_a_database_that_still_holds_such_a_card_only_clearing_the_number_writes_it_and_validation_waits_for_that(
    self, session: AsyncSession
  ) -> None:
    # The state cannot be built with the constraint on, so it is taken off and put back NOT VALID from its own
    # definition; the test's transaction is rolled back.
    c = await seed_company(session)
    check = await scalar(
      session, "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :name AND conrelid = 'public.customers'::regclass", name=CONSTRAINT
    )
    connection = await session.connection()
    await connection.exec_driver_sql(f"ALTER TABLE customers DROP CONSTRAINT {CONSTRAINT}")
    card = await insert_customer(session, c, "individual", PERSONNUMMER, "Anna Andersson")
    await connection.exec_driver_sql(f"ALTER TABLE customers ADD CONSTRAINT {CONSTRAINT} {check} NOT VALID")

    # Any write that keeps the number is refused, even one to another column.
    write_email = "UPDATE customers SET email = 'anna@example.invalid' WHERE id = :id"
    async with refused(session, CONSTRAINT):
      await run(session, write_email, id=card)
    validate = f"ALTER TABLE customers VALIDATE CONSTRAINT {CONSTRAINT}"
    async with refused(session, CONSTRAINT):
      await run(session, validate)
    assert await self.is_validated(session) is False

    # The repair's write: the number moves out, and the card is writable again.
    await run(session, "UPDATE customers SET org_number = NULL, personal_number = :sealed WHERE id = :id", id=card, sealed=SEALED)
    await run(session, write_email, id=card)
    await run(session, validate)
    assert await self.is_validated(session) is True


class TestPersonPartyOrgNumber:
  """A private customer card never leaves its personnummer on its party."""

  async def business_card(self, session: AsyncSession, c: Seeded, name: str = "Anna Andersson") -> tuple[UUID, UUID]:
    card = await insert_customer(session, c, "swedish_business", PERSONNUMMER, name)
    return card, await scalar(session, "SELECT party_id FROM customers WHERE id = :id", id=card)

  async def retype_as_person(self, session: AsyncSession, card: UUID) -> None:
    await run(session, "UPDATE customers SET customer_type = 'individual', org_number = NULL, personal_number = :sealed WHERE id = :id", id=card, sealed=SEALED)

  async def party(self, session: AsyncSession, party_id: UUID) -> tuple[str | None, str]:
    org_number, kind = (await session.execute(text("SELECT org_number, kind FROM parties WHERE id = :id"), {"id": party_id})).one()
    return org_number, kind

  async def last_audit(self, session: AsyncSession, party_id: UUID) -> tuple[dict[str, Any], dict[str, Any]]:
    old_state, new_state = (
      await session.execute(
        text("""
          SELECT old_state, new_state FROM audit_log WHERE table_name = 'parties' AND record_id = :id AND action = 'UPDATE'
          ORDER BY created_at DESC, xmin::text::bigint DESC LIMIT 1
        """),
        {"id": party_id},
      )
    ).one()
    return old_state, new_state

  async def test_turns_the_party_of_a_card_retyped_as_a_private_person_into_a_person_without_a_number_and_audits_it_without_the_number(
    self, session: AsyncSession
  ) -> None:
    c = await seed_company(session)
    card, party_id = await self.business_card(session, c)
    assert await self.party(session, party_id) == (PERSONNUMMER_10, "company")

    await self.retype_as_person(session, card)

    assert await self.party(session, party_id) == (None, "person")
    old_state, new_state = await self.last_audit(session, party_id)
    assert (old_state["org_number_set"], old_state["kind"]) == (True, "company")
    assert "org_number" not in old_state
    assert PERSONNUMMER_10 not in json.dumps([old_state, new_state])

  async def test_keeps_the_number_on_a_party_a_supplier_also_uses_a_sole_trader_is_identified_by_it(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    supplier_party = await insert_supplier(session, c, "Anna Andersson Konsult", PERSONNUMMER)
    card, party_id = await self.business_card(session, c)
    assert party_id == supplier_party
    await self.retype_as_person(session, card)
    assert await self.party(session, party_id) == (PERSONNUMMER_10, "company")

  async def test_keeps_the_number_on_a_party_another_business_card_still_uses(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    card, party_id = await self.business_card(session, c)
    _, other_party = await self.business_card(session, c, "Anna Andersson Firma")
    assert other_party == party_id
    await self.retype_as_person(session, card)
    assert await self.party(session, party_id) == (PERSONNUMMER_10, "company")

  async def test_still_records_the_old_number_when_a_company_party_loses_its_org_number(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    party_id = await insert_supplier(session, c, "Beijer Byggmaterial AB", ORG_NUMBER)
    await run(session, "UPDATE parties SET org_number = NULL WHERE id = :id", id=party_id)
    old_state, _ = await self.last_audit(session, party_id)
    assert old_state["org_number"] == "5564300142"


class TestSupplierAutoDebit:
  """inherit_supplier_auto_debit gives a new supplier invoice its supplier's autogiro flag (crm#1463)."""

  async def supplier(self, session: AsyncSession, c: Seeded, auto_debit: bool | None) -> UUID:
    extra = ("", "") if auto_debit is None else (", auto_debit", f", {str(auto_debit).lower()}")
    return await scalar(
      session,
      f"INSERT INTO suppliers (user_id, company_id, name{extra[0]}) VALUES (:u, :c, 'Banken AB'{extra[1]}) RETURNING id",
      u=c.user_id,
      c=c.company_id,
    )

  async def invoice(self, session: AsyncSession, c: Seeded, supplier_id: UUID, *, explicit: bool = False) -> tuple[UUID, bool]:
    """The invoice and the auto_debit it was stored with; `explicit` sets it to true on the insert."""
    extra = (", auto_debit", ", true") if explicit else ("", "")
    row = (
      await session.execute(
        text(f"""
          INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                         subtotal, vat_amount, total, remaining_amount, status{extra[0]})
          VALUES (:u, :c, :s, (SELECT coalesce(max(arrival_number), 0) + 1 FROM supplier_invoices WHERE company_id = :c),
                  'AG-' || gen_random_uuid(), '2026-10-20', '2026-10-27', 181.1, 0, 181.1, 181.1, 'approved'{extra[1]})
          RETURNING id, auto_debit
        """),
        {"u": c.user_id, "c": c.company_id, "s": supplier_id},
      )
    ).one()
    return row.id, row.auto_debit

  async def test_defaults_to_false_on_both(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    supplier_id = await self.supplier(session, c, None)
    assert await scalar(session, "SELECT auto_debit FROM suppliers WHERE id = :id", id=supplier_id) is False
    assert (await self.invoice(session, c, supplier_id))[1] is False

  async def test_gives_a_new_invoice_its_suppliers_auto_debit(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    assert (await self.invoice(session, c, await self.supplier(session, c, True)))[1] is True

  async def test_inherits_under_a_users_session_too(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    supplier_id = await self.supplier(session, c, True)
    async with as_user(session, c.user_id, c.company_id):
      assert (await self.invoice(session, c, supplier_id))[1] is True

  async def test_keeps_an_explicit_true_on_a_supplier_without_the_flag_and_an_invoices_own_later_change(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    assert (await self.invoice(session, c, await self.supplier(session, c, False), explicit=True))[1] is True

    # Insert-only: switching one invoice back is never overridden.
    invoice_id, inherited = await self.invoice(session, c, await self.supplier(session, c, True))
    assert inherited is True
    assert await scalar(session, "UPDATE supplier_invoices SET auto_debit = false WHERE id = :id RETURNING auto_debit", id=invoice_id) is False

  async def test_never_reads_a_supplier_of_another_company(self, session: AsyncSession) -> None:
    # The trigger matches supplier and company together; no foreign key refuses the pair, so the flag must not carry.
    a, b = await seed_company(session), await seed_company(session)
    assert (await self.invoice(session, a, await self.supplier(session, b, True)))[1] is False
