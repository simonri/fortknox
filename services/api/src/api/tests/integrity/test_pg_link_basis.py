"""Port of tests/pg/link-basis.pg.test.ts: 20261016160000_link_basis_columns,
20261016160100_transactions_link_basis_follows_link, 20261016160200_validate_link_basis_checks and
20261016180100_resolve_link_basis.

Six link tables carry nullable link_basis / link_evidence. The CHECKs hold the vocabulary of src/lib/links/link-basis.ts
(the models' *LinkBasis enums, and LINK_BASES pinned by the parity fixture) and are validated; rows written without a
basis stay NULL. On transactions the basis describes the current verifikat link only: the kept triggers
transactions_link_basis_1_note_stamp / _2_follows_link clear it when journal_entry_id changes without a new basis, and
keep it when the link moves between a verifikat and its correction.

resolve_link_basis is a python_service in Fortknox (api.common.link_basis): the same answer as resolveLinkBasis without
a pending operation, for every door and every actor, passed or read from the transaction's app.actor_type (Accounted's
gnubok.actor_type), and it never raises. The SQL-catalogue half of the last case (grants, SECURITY INVOKER, STABLE,
search_path) is dropped: there is no SQL function (PLAN 4.1 step 4).
"""

import json
import re
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.link_basis import resolve_link_basis
from api.models.banking import TransactionLinkBasis, TransactionVoucherLinkBasis
from api.models.documents import DocumentAttachmentLinkBasis
from api.models.invoicing import InvoicePaymentLinkBasis
from api.models.purchasing import SupplierInvoicePaymentLinkBasis
from api.models.reconciliation import AccountReconciliationSettlementLinkBasis
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_lines, insert_posted_journal_entry, insert_transaction, post, refused, seed_company
from api.tests.parity.conftest import load_parity
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINK_TABLES = {
  "transactions": TransactionLinkBasis,
  "transaction_voucher_links": TransactionVoucherLinkBasis,
  "invoice_payments": InvoicePaymentLinkBasis,
  "supplier_invoice_payments": SupplierInvoicePaymentLinkBasis,
  "document_attachments": DocumentAttachmentLinkBasis,
  "account_reconciliation_settlements": AccountReconciliationSettlementLinkBasis,
}

VALUES = load_parity("platform/link_basis_values.expected.json.gz").cases[0].result
LINK_BASES: list[str] = VALUES["LINK_BASES"]
GRID: list[dict[str, Any]] = VALUES["grid"]

_voucher = iter(range(1, 1_000_000))


async def posted_entry(session: AsyncSession, owner: Seeded, correction_of: UUID | None = None) -> UUID:
  """A posted verifikat that books +1000 on 1930, optionally the correction of another."""
  lines = (Line("1930", debit_amount=1000), Line("3001", credit_amount=1000))
  if correction_of is None:
    return await insert_posted_journal_entry(session, owner, voucher_number=next(_voucher), entry_date=date(2026, 6, 1), lines=lines)
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
         entry_date, description, source_type, status, correction_of_id)
      VALUES (:id, :u, :c, :fp, 0, 'A', '2026-06-02', 'Rättelse', 'manual', 'draft', :original)
    """),
    {"id": entry_id, "u": owner.user_id, "c": owner.company_id, "fp": owner.fiscal_period_id, "original": correction_of},
  )
  await insert_lines(session, entry_id, lines)
  await post(session, entry_id)
  return entry_id


async def basis_of(session: AsyncSession, transaction_id: UUID) -> dict[str, Any]:
  row = (await session.execute(text("SELECT link_basis, link_evidence FROM transactions WHERE id = :t"), {"t": transaction_id})).one()
  return {"link_basis": row[0], "link_evidence": row[1]}


async def point(session: AsyncSession, transaction_id: UUID, entry_id: UUID | None) -> None:
  await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"t": transaction_id, "e": entry_id})


async def linked_transaction(
  session: AsyncSession, owner: Seeded, entry_id: UUID, basis: str = "user_confirmed", evidence: object | None = {"score": 0.9}
) -> UUID:
  tx = await insert_transaction(session, owner.company_id, owner.user_id, amount=1000, transaction_date=date(2026, 6, 1))
  await session.execute(
    text("UPDATE transactions SET journal_entry_id = :e, link_basis = :b, link_evidence = CAST(:ev AS jsonb) WHERE id = :t"),
    {"t": tx, "e": entry_id, "b": basis, "ev": None if evidence is None else json.dumps(evidence)},
  )
  return tx


class TestLinkBasisColumns:
  async def test_every_link_table_has_nullable_link_basis_text_and_link_evidence_jsonb(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text("""
          SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns
           WHERE table_schema = 'public' AND column_name IN ('link_basis', 'link_evidence') AND table_name = ANY(:tables)
           ORDER BY table_name, column_name
        """),
        {"tables": list(LINK_TABLES)},
      )
    ).all()
    assert len(rows) == len(LINK_TABLES) * 2
    for table_name, column_name, data_type, is_nullable in rows:
      assert is_nullable == "YES", f"{table_name}.{column_name}"
      assert data_type == ("text" if column_name == "link_basis" else "jsonb")

  async def test_the_checks_are_validated_and_hold_exactly_the_vocabulary_in_code(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(
        text(r"""
          SELECT c.conname, c.convalidated, pg_get_constraintdef(c.oid) AS definition
            FROM pg_constraint c
           WHERE c.conname LIKE '%\_link\_basis\_check' OR c.conname LIKE '%\_link\_evidence\_check'
        """)
      )
    ).all()
    by_name = {r.conname: r for r in rows}
    for table, enum in LINK_TABLES.items():
      basis = by_name.get(f"{table}_link_basis_check")
      evidence = by_name.get(f"{table}_link_evidence_check")
      assert basis is not None and basis.convalidated is True, f"{table} basis"
      assert evidence is not None and evidence.convalidated is True, f"{table} evidence"
      values = re.findall(r"'([a-z_]+)'::text", basis.definition)
      assert values == LINK_BASES, table
      assert [e.value for e in enum] == LINK_BASES, table

  async def test_refuses_a_basis_outside_the_vocabulary_and_evidence_that_is_not_a_small_object(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    tx = await insert_transaction(session, owner.company_id, owner.user_id)
    async with refused(session, "transactions_link_basis_check"):
      await session.execute(text("UPDATE transactions SET link_basis = 'guessed' WHERE id = :t"), {"t": tx})
    async with refused(session, "transactions_link_evidence_check"):
      await session.execute(text("""UPDATE transactions SET link_evidence = '["x"]'::jsonb WHERE id = :t"""), {"t": tx})
    async with refused(session, "transactions_link_evidence_check"):
      await session.execute(text("UPDATE transactions SET link_evidence = jsonb_build_object('reference', repeat('x', 2100)) WHERE id = :t"), {"t": tx})
    for basis in LINK_BASES:
      await session.execute(text("UPDATE transactions SET link_basis = :b WHERE id = :t"), {"t": tx, "b": basis})

  async def test_a_row_written_without_a_basis_stays_null(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    entry = await posted_entry(session, owner)
    tx = await insert_transaction(session, owner.company_id, owner.user_id, amount=1000, transaction_date=date(2026, 6, 1))
    await point(session, tx, entry)
    assert await basis_of(session, tx) == {"link_basis": None, "link_evidence": None}


class TestTransactionsBasisFollowsTheLink:
  async def test_keeps_the_basis_a_link_was_stamped_with_and_an_update_of_another_column_leaves_it_alone(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    entry = await posted_entry(session, owner)
    tx = await linked_transaction(session, owner, entry)
    assert await basis_of(session, tx) == {"link_basis": "user_confirmed", "link_evidence": {"score": 0.9}}
    await session.execute(text("UPDATE transactions SET description = 'Ny text' WHERE id = :t"), {"t": tx})
    assert (await basis_of(session, tx))["link_basis"] == "user_confirmed"

  async def test_clears_the_basis_when_the_link_is_removed(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    entry = await posted_entry(session, owner)
    tx = await linked_transaction(session, owner, entry)
    await point(session, tx, None)
    assert await basis_of(session, tx) == {"link_basis": None, "link_evidence": None}

  async def test_clears_the_basis_on_a_move_to_an_unrelated_verifikat_without_a_new_basis_keeps_a_new_one(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    first = await posted_entry(session, owner)
    other = await posted_entry(session, owner)
    third = await posted_entry(session, owner)
    tx = await linked_transaction(session, owner, first)
    await point(session, tx, other)
    assert await basis_of(session, tx) == {"link_basis": None, "link_evidence": None}

    await session.execute(
      text(
        """UPDATE transactions SET journal_entry_id = :e, link_basis = 'rule_amount_date', link_evidence = '{"rule_id":"auto_exact"}'::jsonb WHERE id = :t"""
      ),
      {"t": tx, "e": third},
    )
    assert await basis_of(session, tx) == {"link_basis": "rule_amount_date", "link_evidence": {"rule_id": "auto_exact"}}

  async def test_keeps_a_basis_the_same_update_sets_even_the_value_the_row_already_had(self, session: AsyncSession) -> None:
    # A person links the bank row to a verifikat, then matches it to an invoice, which re-points it to the payment
    # verifikat: user_confirmed twice.
    owner = await seed_company(session)
    first = await posted_entry(session, owner)
    payment = await posted_entry(session, owner)
    tx = await linked_transaction(session, owner, first, "user_confirmed", None)
    await session.execute(
      text("UPDATE transactions SET journal_entry_id = :e, link_basis = 'user_confirmed', link_evidence = NULL WHERE id = :t"), {"t": tx, "e": payment}
    )
    assert await basis_of(session, tx) == {"link_basis": "user_confirmed", "link_evidence": None}

    # A multi-row UPDATE notes each row on its own: the stamped row keeps its basis, an unstamped re-point in the next
    # statement clears.
    other = await posted_entry(session, owner)
    tx2 = await linked_transaction(session, owner, first, "rule_amount_date", {"rule_id": "auto_exact"})
    await session.execute(
      text("UPDATE transactions SET journal_entry_id = :e, link_basis = link_basis WHERE id = ANY(:ids)").bindparams(
        bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=True)))
      ),
      {"ids": [tx, tx2], "e": other},
    )
    assert (await basis_of(session, tx))["link_basis"] == "user_confirmed"
    assert (await basis_of(session, tx2))["link_basis"] == "rule_amount_date"
    await point(session, tx2, first)
    assert await basis_of(session, tx2) == {"link_basis": None, "link_evidence": None}

  async def test_keeps_the_basis_when_the_link_moves_to_the_correction_of_its_verifikat_and_back(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    original = await posted_entry(session, owner)
    correction = await posted_entry(session, owner, original)
    tx = await linked_transaction(session, owner, original, "user_created", {"pending_operation_id": str(uuid4())})
    before = await basis_of(session, tx)

    await point(session, tx, correction)
    assert await basis_of(session, tx) == before

    # delete_last_voucher points the row back at the original when it deletes the correction.
    await point(session, tx, original)
    assert await basis_of(session, tx) == before

  async def test_runs_for_a_member_the_correction_lookup_sees_the_company_verifikat(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    original = await posted_entry(session, owner)
    correction = await posted_entry(session, owner, original)
    unrelated = await posted_entry(session, owner)
    tx = await linked_transaction(session, owner, original, "user_confirmed", None)

    async with as_user(session, owner.user_id, owner.company_id):
      await point(session, tx, correction)
      followed = (await basis_of(session, tx))["link_basis"]
    assert followed == "user_confirmed"

    async with as_user(session, owner.user_id, owner.company_id):
      await point(session, tx, unrelated)
      cleared = (await basis_of(session, tx))["link_basis"]
    assert cleared is None


async def _with_actor_setting(session: AsyncSession, actor: str | None) -> None:
  await session.execute(text("SELECT set_config('app.actor_type', :a, true)"), {"a": actor or ""})


class TestResolveLinkBasis:
  """The port of the SQL twin of linkBasisColumns."""

  async def test_answers_what_resolve_link_basis_answers_for_every_door_and_actor_passed_or_read_from_the_setting(self, session: AsyncSession) -> None:
    assert len(GRID) == 7 * 12
    for case in GRID:
      door, actor, expected = case["door"], case["actor"], case["basis"]
      await _with_actor_setting(session, None)
      assert await resolve_link_basis(session, door, actor) == expected, f"{door}, p_actor_type {actor!r}"
      await _with_actor_setting(session, actor)
      assert await resolve_link_basis(session, door) == expected, f"{door}, app.actor_type {actor!r}"
    await _with_actor_setting(session, None)

  async def test_a_passed_actor_wins_over_the_setting_an_empty_one_falls_back_to_it(self, session: AsyncSession) -> None:
    await _with_actor_setting(session, "api_key")
    person = await resolve_link_basis(session, "user_created", "user")
    empty = await resolve_link_basis(session, "user_created", "")
    none = await resolve_link_basis(session, "user_created")
    await _with_actor_setting(session, None)
    assert {"person": person, "empty": empty, "none": none} == {"person": "user_created", "empty": "client_asserted", "none": "client_asserted"}

  async def test_never_raises_none_for_a_door_outside_the_door_vocabulary_the_door_for_any_setting(self, session: AsyncSession) -> None:
    doors = [None, "", "guessed", "client_asserted", "agent_proposed_user_approved", "agent_autonomous_within_grant", "USER_CREATED"]
    assert [await resolve_link_basis(session, d) for d in doors] == [None] * 7

    await session.execute(text("SELECT set_config('app.actor_type', repeat('x', 5000) || E'\\n''; DROP TABLE x; --', true)"))
    odd = await resolve_link_basis(session, "user_confirmed")
    await _with_actor_setting(session, None)
    assert odd == "user_confirmed"

  async def test_runs_for_a_member_and_for_the_service_role(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    async with as_user(session, owner.user_id, owner.company_id):
      as_member = await resolve_link_basis(session, "user_confirmed", "mcp_oauth")
    assert as_member == "client_asserted"
    assert await resolve_link_basis(session, "user_created", "cron") == "system_derived"
