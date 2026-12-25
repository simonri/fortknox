"""Port of src/lib/transactions/__tests__/clearing-proposals.test.ts (9): the bank side of the clearing proposals. Which rows
may be offered one, what a proposer is asked and sees, own-account transfers, a failing proposer, and the open and cleared
rows it may ask for, on real rows.

The case for a database that lacks the ledger RPC has no counterpart: the cleared rows are one statement here."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.clearing_proposals import ClearingBankRows, ClearingProposer, clearing_candidate, propose_clearings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

OWN_IBAN = "SE4550000000058398257466"


def incoming(**overrides: Any) -> dict[str, Any]:
  return make_transaction(
    **{"amount": 145.5, "date": "2026-10-06", "description": "REF 1834", "original_description": "REF 1834", "merchant_name": None, **overrides}
  )


class Proposer:
  def __init__(self, answer: Any) -> None:
    self.asked: list[list[dict[str, Any]]] = []
    self.answer = answer

  async def __call__(self, _session: Any, _company: Any, asked: list[dict[str, Any]], _bank: Any) -> dict[str, Any]:
    self.asked.append(asked)
    return {i: {"template_id": "clearing:pos:swish", "description_sv": i} for i in self.answer([r["id"] for r in asked])}

  def proposer(self) -> ClearingProposer:
    return ClearingProposer(id="test", module="pos", propose=self)


def everyone() -> Proposer:
  return Proposer(lambda ids: ids)


class Log:
  def __init__(self) -> None:
    self.warnings: list[tuple[str, dict[str, Any]]] = []

  def warning(self, message: str, **fields: Any) -> None:
    self.warnings.append((message, fields))


class TestClearingCandidate:
  def test_takes_open_incoming_rows_only_without_a_stronger_match(self) -> None:
    assert clearing_candidate(incoming()) is True
    for refused in (
      {"amount": -145.5},
      {"journal_entry_id": "je-1"},
      {"is_ignored": True},
      {"is_business": False},
      {"potential_invoice_id": "inv-1"},
      {"invoice_id": "inv-1"},
      {"potential_supplier_invoice_id": "si-1"},
      {"potential_rot_rut_payout_request_id": "rr-1"},
      {"potential_journal_entry_id": "je-2"},
    ):
      assert clearing_candidate(incoming(**refused)) is False, refused


@pytest.mark.asyncio
class TestProposeClearings:
  async def test_asks_the_proposers_about_the_candidates_only_and_never_when_there_is_none(self, session: AsyncSession, company: UUID) -> None:
    p = everyone()
    out = await propose_clearings(session, company, [incoming(id="tx-open"), incoming(id="tx-paid", journal_entry_id="je-1")], [p.proposer()])
    assert list(out) == ["tx-open"]
    assert p.asked == [
      [{"id": "tx-open", "date": "2026-10-06", "amount": 145.5, "currency": "SEK", "text": "REF 1834", "merchant_name": None, "transaction_method": None}]
    ]
    none = everyone()
    assert await propose_clearings(session, company, [incoming(amount=-10)], [none.proposer()]) == {}
    assert none.asked == []

  async def test_drops_a_row_that_is_a_transfer_from_one_of_the_companys_own_accounts(self, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, iban="SE45 5000 0000 0583 9825 7466")
    own = incoming(id="tx-own", counterparty_iban=OWN_IBAN.lower())
    other = incoming(id="tx-other", counterparty_iban="SE3550000000054910000003")
    assert list(await propose_clearings(session, company, [own, other], [everyone().proposer()])) == ["tx-other"]

  async def test_reads_no_cash_accounts_when_nothing_was_proposed(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(_self: Any) -> Any:
      raise AssertionError("cash accounts were read")

    monkeypatch.setattr(ClearingBankRows, "own_ibans", read)
    row = incoming(counterparty_iban="SE3550000000054910000003")
    assert await propose_clearings(session, company, [row], [Proposer(lambda _ids: []).proposer()]) == {}

  async def test_logs_a_failing_proposer_and_goes_on_with_the_next(self, session: AsyncSession, company: UUID) -> None:
    async def broken(*_args: Any) -> Any:
      await session.execute(text("SELECT * FROM no_such_table"))

    log = Log()
    proposers = [ClearingProposer(id="broken", module="pos", propose=broken), everyone().proposer()]
    # The broken proposer's failed statement leaves the session usable: the next read is the own accounts.
    row = incoming(id="tx-1", counterparty_iban="SE3550000000054910000003")
    assert list(await propose_clearings(session, company, [row], proposers, log)) == ["tx-1"]
    [(message, fields)] = log.warnings
    assert "failed" in message
    assert fields["proposer"] == "broken"


@pytest.mark.asyncio
class TestClearingBankRows:
  async def row(self, session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
    values = {"amount": Decimal("145.5"), "tx_date": date(2026, 10, 6), "description": "REF 1834", **columns}
    async with replica(session):
      return str(await insert_transaction(session, company, user.id, **values))

  async def test_open_the_candidates_in_the_window_without_own_account_transfers(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_cash_account(session, company, iban=OWN_IBAN)
    a = await self.row(session, company, user)
    await self.row(session, company, user, potential_invoice_id=uuid4())
    await self.row(session, company, user, counterparty_iban=OWN_IBAN)
    await self.row(session, company, user, amount=Decimal(-10))
    await self.row(session, company, user, tx_date=date(2026, 10, 12))
    found = await ClearingBankRows(session, company).open("2026-09-15", "2026-10-11")
    assert [r["id"] for r in found] == [a]
    assert found[0] == {
      "id": a, "date": "2026-10-06", "amount": 145.5, "currency": "SEK", "text": "REF 1834", "merchant_name": None, "transaction_method": None,
    }  # fmt: skip

  async def test_cleared_the_incoming_rows_of_verifikat_crediting_the_account_by_pointer_and_by_bank_line_link_in_the_window(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period = await insert_period(session, company, user.id)

    async def entry(day: date, *lines: tuple[str, Any, Any]) -> UUID:
      return (await insert_entry(session, company, user.id, period, list(lines), entry_date=day))[0]

    async def linked_row(entry_id: UUID, **columns: Any) -> str:
      tx_id = await self.row(session, company, user, **columns)
      async with replica(session):
        await session.execute(
          text(
            "INSERT INTO transaction_voucher_links (company_id, transaction_id, journal_entry_id, role, allocated_amount, user_id) "
            + "VALUES (:c, CAST(:t AS uuid), :e, 'bank_line', 1, :u)"
          ),
          {"c": company, "t": tx_id, "e": entry_id, "u": user.id},
        )
      return tx_id

    pointed_at = await entry(date(2026, 10, 6), ("1930", 145.5, 0), ("1686", 0, 145.5))
    # A samlingsverifikat may be dated up to a month after its rows.
    month_end = await entry(date(2026, 11, 11), ("1930", 300, 0), ("1686", 0, 300))
    too_late = await entry(date(2026, 11, 12), ("1930", 300, 0), ("1686", 0, 300))
    day_voucher = await entry(date(2026, 10, 6), ("1686", 10_000, 0), ("3001", 0, 10_000))
    pointer = await self.row(session, company, user, journal_entry_id=pointed_at)
    linked = await linked_row(month_end, tx_date=date(2026, 10, 7), amount=Decimal(300))
    await linked_row(month_end, tx_date=date(2026, 12, 1))
    await self.row(session, company, user, journal_entry_id=too_late)
    await self.row(session, company, user, journal_entry_id=day_voucher)

    cleared = await ClearingBankRows(session, company).cleared(["1686"], "2026-09-15", "2026-10-11")
    assert [r["id"] for r in cleared] == sorted([pointer, linked])

  async def test_cleared_nothing_to_read_without_accounts(self, company: UUID) -> None:
    assert await ClearingBankRows(None, company).cleared([], "2026-09-15", "2026-10-11") == []  # type: ignore[arg-type]
