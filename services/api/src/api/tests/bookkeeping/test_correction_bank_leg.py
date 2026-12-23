"""Ports of src/lib/core/bookkeeping/__tests__/correction-bank-leg.test.ts (10 cases) and
correction-bank-leg-moved.pg.test.ts (2 cases, crm#1433), on real rows.

The settlement account of a bank row is what bank_anchor_settlement_account resolves from its cash account; the anchor
guard (guard_cash_transaction_binding) is the database's own.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import correction_bank_leg
from api.bookkeeping.correction_bank_leg import assert_correction_keeps_bank_account
from api.bookkeeping.service import CorrectionBankAccountChangedError
from api.tests.bookkeeping.journal_fixtures import entry
from api.tests.fixtures.pg import Line, Seeded, insert_cash_account, insert_transaction, refused, scalar, seed_company
from api.transactions.service import release_reversed_entry_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def D(account_number: str, amount: float) -> dict[str, Any]:
  return {"account_number": account_number, "debit_amount": amount, "credit_amount": 0}


def C(account_number: str, amount: float) -> dict[str, Any]:
  return {"account_number": account_number, "debit_amount": 0, "credit_amount": amount}


ORIGINAL = [D("5420", 1999), C("1930", 1999)]
MOVED_TO_1931 = [D("5420", 1999), C("1931", 1999)]


def as_rows(lines: list[dict[str, Any]]) -> tuple[Line, ...]:
  return tuple(Line(ln["account_number"], str(ln["debit_amount"]), str(ln["credit_amount"])) for ln in lines)


async def booked(session: AsyncSession, original: list[dict[str, Any]] = ORIGINAL, *, cash_ledgers: tuple[str, ...] = ("1930",)) -> tuple[Seeded, str, dict]:
  """A company with a cash account per ledger (the first is the primary) and the original verifikat, posted."""
  s = await seed_company(session)
  cash = {ledger: await insert_cash_account(session, s.company_id, ledger, is_primary=i == 0) for i, ledger in enumerate(cash_ledgers)}
  return s, str(await entry(session, s, number=1, lines=as_rows(original))), cash


async def bank_row(session: AsyncSession, s: Seeded, amount: str = "-1999", *, anchor: str | None, cash_account_id: UUID | None) -> UUID:
  return await insert_transaction(
    session, s.company_id, s.user_id, amount=Decimal(amount), journal_entry_id=UUID(anchor) if anchor else None, cash_account_id=cash_account_id
  )


class TestAssertCorrectionKeepsBankAccount:
  async def test_refuses_moving_a_withdrawal_from_the_bank_rows_1930_to_1931_naming_both_accounts(self, session: AsyncSession) -> None:
    s, orig, cash = await booked(session, cash_ledgers=("1930", "1931"))
    await bank_row(session, s, anchor=orig, cash_account_id=cash["1930"])
    with pytest.raises(CorrectionBankAccountChangedError) as err:
      await assert_correction_keeps_bank_account(session, s.company_id, orig, ORIGINAL, MOVED_TO_1931)
    error: Any = err.value
    assert (error.bankAccount, error.movedTo) == ("1930", ["1931"])
    for part in ("konto 1930", "till 1931", "makulera verifikationen"):
      assert part in str(error)

  async def test_refuses_moving_a_deposit_to_a_19xx_account_with_no_cash_account_behind_it(self, session: AsyncSession) -> None:
    original = [D("1930", 54.53), C("8311", 54.53)]
    s, orig, cash = await booked(session, original)
    await bank_row(session, s, "54.53", anchor=orig, cash_account_id=cash["1930"])
    with pytest.raises(CorrectionBankAccountChangedError):
      await assert_correction_keeps_bank_account(session, s.company_id, orig, original, [D("1941", 54.53), C("8311", 54.53)])

  async def test_refuses_moving_the_leg_to_a_cash_account_ledger_outside_19xx(self, session: AsyncSession) -> None:
    s, orig, cash = await booked(session, cash_ledgers=("1930", "1630"))
    await bank_row(session, s, anchor=orig, cash_account_id=cash["1930"])
    with pytest.raises(CorrectionBankAccountChangedError):
      await assert_correction_keeps_bank_account(session, s.company_id, orig, ORIGINAL, [D("5420", 1999), C("1630", 1999)])

  async def test_refuses_the_move_for_a_row_anchored_only_through_the_junction_samlingsverifikat(self, session: AsyncSession) -> None:
    s, orig, cash = await booked(session, cash_ledgers=("1930", "1931"))
    tx = await bank_row(session, s, anchor=None, cash_account_id=cash["1930"])
    await session.execute(
      text("""
        INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
        VALUES (:id, :u, :c, :t, CAST(:je AS uuid), -1999, 'bank_line')
      """),
      {"id": uuid4(), "u": s.user_id, "c": s.company_id, "t": tx, "je": orig},
    )
    with pytest.raises(CorrectionBankAccountChangedError):
      await assert_correction_keeps_bank_account(session, s.company_id, orig, ORIGINAL, MOVED_TO_1931)

  async def test_lets_a_correction_take_the_bank_leg_out_a_purchase_rebooked_as_a_supplier_invoice_crm_1433(self, session: AsyncSession) -> None:
    s, orig, cash = await booked(session, cash_ledgers=("1930", "1931"))
    await bank_row(session, s, anchor=orig, cash_account_id=cash["1930"])
    await assert_correction_keeps_bank_account(session, s.company_id, orig, ORIGINAL, [D("5420", 1999), C("2440", 1999)])

  async def test_lets_a_correction_that_keeps_the_bank_leg_through_without_reading_the_cash_accounts(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, orig, cash = await booked(session)
    await bank_row(session, s, anchor=orig, cash_account_id=cash["1930"])
    reads: list[str] = []
    real = correction_bank_leg._rows

    async def recorded(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[Any]:
      reads.append(sql)
      return await real(session, sql, params)

    monkeypatch.setattr(correction_bank_leg, "_rows", recorded)
    await assert_correction_keeps_bank_account(session, s.company_id, orig, ORIGINAL, [D("5410", 1999), C("1930", 1999)])
    assert reads and not any("FROM cash_accounts" in sql for sql in reads)

  async def test_does_not_judge_a_verifikat_with_no_bank_row(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, orig, _ = await booked(session, cash_ledgers=("1930", "1931"))
    monkeypatch.setattr(correction_bank_leg, "_settlement_account", None)  # never asked
    await assert_correction_keeps_bank_account(session, s.company_id, orig, ORIGINAL, MOVED_TO_1931)

  async def test_does_not_judge_an_anchor_whose_original_never_booked_the_rows_leg_from_before_the_anchor_guard(self, session: AsyncSession) -> None:
    s, orig, cash = await booked(session, cash_ledgers=("1930", "1931"))
    # The guard refuses such an anchor today, so the row is written past it.
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await bank_row(session, s, anchor=orig, cash_account_id=cash["1931"])
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    await assert_correction_keeps_bank_account(session, s.company_id, orig, ORIGINAL, [D("5420", 1999), C("1932", 1999)])

  async def test_does_not_judge_a_row_with_no_cash_account_a_csv_import_the_bank_names_no_account_for_it(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s, orig, _ = await booked(session, cash_ledgers=("1930", "1931"))
    await bank_row(session, s, anchor=orig, cash_account_id=None)
    monkeypatch.setattr(correction_bank_leg, "_settlement_account", None)  # never asked
    await assert_correction_keeps_bank_account(session, s.company_id, orig, ORIGINAL, MOVED_TO_1931)

  async def test_does_not_judge_a_row_whose_settlement_account_cannot_be_resolved(self, session: AsyncSession) -> None:
    s, orig, cash = await booked(session, cash_ledgers=("1930", "1931"))
    await bank_row(session, s, anchor=orig, cash_account_id=cash["1930"])
    await session.execute(
      text("""
        CREATE OR REPLACE FUNCTION public.bank_anchor_settlement_account(p_company_id uuid, p_cash_account_id uuid, p_currency text)
        RETURNS text LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'BANK_ANCHOR_CASH_ACCOUNT_CHANGED'; END $$
      """)
    )
    await assert_correction_keeps_bank_account(session, s.company_id, orig, ORIGINAL, MOVED_TO_1931)


POINTER_RELINK = text(
  "UPDATE transactions SET journal_entry_id = CAST(:to AS uuid) WHERE company_id = :c AND journal_entry_id = CAST(:from_ AS uuid) RETURNING id"
)


async def seed_corrected_bank_booking(session: AsyncSession, *corrected: Line) -> tuple[Seeded, str, str, UUID]:
  """The bank row booked from itself, then the original reversed and corrected with the lines `corrected`."""
  s = await seed_company(session)
  cash = await insert_cash_account(session, s.company_id, "1930", is_primary=True)
  original = str(await entry(session, s, number=1, lines=(Line("5800", "3388.13", 0), Line("1930", 0, "3388.13"))))
  tx = await bank_row(session, s, "-3388.13", anchor=original, cash_account_id=cash)
  await session.execute(text("UPDATE transactions SET is_business = true WHERE id = :id"), {"id": tx})
  await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = CAST(:id AS uuid)"), {"id": original})
  correction = str(await entry(session, s, number=2, lines=corrected, correction_of_id=UUID(original)))
  return s, original, correction, tx


async def row_of(session: AsyncSession, tx: UUID) -> tuple[str | None, bool | None, bool]:
  """The row's pointer, is_business and whether it is booked: is_transaction_booked at f55bc8614 is this read of
  bank_row_anchors (the kept SQL function is banking's, still at the previous pin)."""
  sql = """
    SELECT journal_entry_id::text, is_business, EXISTS (SELECT 1 FROM bank_row_anchors a WHERE a.transaction_id = t.id)
      FROM transactions t WHERE id = :id
  """
  row = (await session.execute(text(sql), {"id": tx})).one()
  return tuple(row)  # type: ignore[return-value]


class TestTheBankLegMoved:
  """crm#1433. A purchase booked from its bank row (cost / 1930) is corrected into a supplier invoice (cost / 2440).
  correct_entry first tries to move the bank row to the correction; the correction has no bank leg, so
  guard_cash_transaction_binding refuses. The row must then be released the way a storno releases it, so it returns to
  Att bokföra and can be matched to the verifikat that books the payment. These run the statements the service issues."""

  async def test_a_correction_without_the_bank_leg_cannot_take_the_row_the_release_puts_it_back_matchable_to_the_payment(self, session: AsyncSession) -> None:
    s, original, correction, tx = await seed_corrected_bank_booking(session, Line("5800", "3388.13", 0), Line("2440", 0, "3388.13"))
    payment = str(await entry(session, s, number=3, lines=(Line("2440", "3388.13", 0), Line("1930", 0, "3388.13"))))
    async with refused(session, "BANK_ANCHOR_SETTLEMENT_CHANGED"):
      await session.execute(POINTER_RELINK, {"to": correction, "c": s.company_id, "from_": original})
    # Without the release the row would stop here, on the reversed original. Nothing books its money.
    assert await row_of(session, tx) == (original, True, False)

    assert await release_reversed_entry_transactions(session, s.company_id, original) == {"released": 1, "dropped": 0}
    assert await row_of(session, tx) == (None, None, False)

    # Back in Att bokföra, the row links to the payment like any manual match.
    await session.execute(
      text("UPDATE transactions SET journal_entry_id = CAST(:je AS uuid), is_business = true, reconciliation_method = 'manual' WHERE id = :id"),
      {"je": payment, "id": tx},
    )
    assert await row_of(session, tx) == (payment, True, True)

  async def test_a_correction_that_keeps_the_bank_leg_still_takes_the_row_and_the_release_then_finds_nothing(self, session: AsyncSession) -> None:
    s, original, correction, tx = await seed_corrected_bank_booking(session, Line("6110", "3388.13", 0), Line("1930", 0, "3388.13"))
    moved = (await session.execute(POINTER_RELINK, {"to": correction, "c": s.company_id, "from_": original})).all()
    assert len(moved) == 1
    assert await release_reversed_entry_transactions(session, s.company_id, original) == {"released": 0, "dropped": 0}
    assert await row_of(session, tx) == (correction, True, True)
    assert await scalar(session, "SELECT count(*) FROM transactions WHERE company_id = :c", c=s.company_id) == 1
