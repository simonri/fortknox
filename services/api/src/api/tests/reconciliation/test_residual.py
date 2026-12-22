"""src/lib/reconciliation/__tests__/residual.test.ts, on real rows: the cash account, the bank rows and the verifikat are
in the database, and the link (matchPairs) and the booking (the engine) run for real. The TS mocked both; where a case
needs one of them to fail, that one is replaced (a refused booking, matchPairs' skipped answer)."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine, posting_port
from api.reconciliation import actions
from api.reconciliation.actions import MatchPairsResult
from api.reconciliation.residual import ReconciliationResidualError, book_residual_and_link, residual_business_event
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.fakes import MatchLog, install_fakes
from api.tests.reconciliation.rows import L, cash_account, entry, transaction, tx_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ON = date(2026, 8, 5)


@pytest.fixture
def match_log(monkeypatch: pytest.MonkeyPatch) -> MatchLog:
  return install_fakes(monkeypatch)


async def scene(session: AsyncSession, s: Seeded, tx_amount: str | int, net: int = -1000) -> tuple[str, str, str]:
  """The TS fixture: a 1930 cash account, one open bank row of `tx_amount` on 2026-08-05 and a posted 'Faktura 1234'
  verifikat netting `net` on 1930 against 2440. Returns (account key, transaction id, entry id)."""
  cash = await cash_account(session, s.company_id, "1930", is_primary=True)
  tx = await transaction(session, s, tx_amount, ON, cash_account_id=cash, description="Leverantör AB")
  amount = abs(net)
  lines = (L("2440", debit_amount=amount), L("1930", credit_amount=amount)) if net < 0 else (L("1930", debit_amount=amount), L("3001", credit_amount=amount))
  # Voucher 900 keeps clear of the numbers the engine hands the residual verifikat.
  je = await entry(session, s, 900, lines, on=date(2026, 8, 1), description="Faktura 1234")
  return f"bank:{cash}", str(tx), str(je)


def body(tx: str, je: str, kind: str = "bank_fee") -> dict[str, Any]:
  return {"external_ids": [tx], "journal_entry_id": je, "kind": kind}


class TestBookResidualAndLink:
  async def test_returns_none_for_an_unknown_account_refuses_the_skattekonto_refuses_an_unknown_kind(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    t1, e1 = str(uuid4()), str(uuid4())
    assert await book_residual_and_link(session, tenant.company_id, tenant.user_id, "nope", body(t1, e1)) is None
    with pytest.raises(ReconciliationResidualError) as skv:
      await book_residual_and_link(session, tenant.company_id, tenant.user_id, "skattekonto", body(t1, e1))
    assert skv.value.code == "RESIDUAL_UNSUPPORTED_KIND"
    # A cash account this company does not have.
    assert await book_residual_and_link(session, tenant.company_id, tenant.user_id, f"bank:{uuid4()}", body(t1, e1)) is None
    key, tx, je = await scene(session, tenant, -1010)
    with pytest.raises(ReconciliationResidualError) as kind:
      await book_residual_and_link(session, tenant.company_id, tenant.user_id, key, body(tx, je, "gift"))
    assert kind.value.code == "RESIDUAL_UNSUPPORTED_KIND"

  async def test_refuses_a_foreign_bank_account_before_it_reads_or_books_anything(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # accounted#58: +101 EUR of rows against a 1,150 kr bank leg used to read as a 1,049 kr residual: the rows'
    # currency subtracted from kronor. The row and the verifikat do not exist, so reading them would answer another code.
    cash = await cash_account(session, tenant.company_id, "1932", currency="EUR")
    match, create = Recorder(), Recorder()
    monkeypatch.setattr(actions, "match_pairs", match)
    monkeypatch.setattr(engine, "create_journal_entry", create)
    with pytest.raises(ReconciliationResidualError) as refused:
      await book_residual_and_link(session, tenant.company_id, tenant.user_id, f"bank:{cash}", body(str(uuid4()), str(uuid4()), "rounding"), dry_run=True)
    assert refused.value.code == "RESIDUAL_FOREIGN_CURRENCY"
    assert refused.value.message == (
      "Restbelopp bokförs bara på bankkonton i kronor. Kontot är i EUR: bokför avgiften eller räntan som ett eget verifikat med "  # noqa: ISC002
      "beloppet i kronor och koppla transaktionerna till verifikaten."
    )
    assert (match.calls, create.calls) == ([], [])

  async def test_previews_a_bank_fee_expense_on_6570_against_the_bank_account_dated_on_the_transaction(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    key, tx, je = await scene(session, tenant, -1010)
    match = Recorder()
    monkeypatch.setattr(actions, "match_pairs", match)
    result = await book_residual_and_link(session, tenant.company_id, tenant.user_id, key, body(tx, je), dry_run=True)
    assert result is not None and result["dry_run"] is True
    would = result["would_book"]
    assert (would["residual_amount"], would["counter_account"], would["entry_date"], would["description"]) == (
      Decimal(-10),
      "6570",
      "2026-08-05",
      "Bankavgift: Faktura 1234",
    )
    assert would["lines"] == [
      {"account_number": "6570", "debit_amount": 10, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 10},
    ]
    assert match.calls == []
    assert (await tx_row(session, UUID(tx)))["journal_entry_id"] is None

  async def test_trims_the_description_as_js_trim_does(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Not a TS case: String.prototype.trim strips U+FEFF but keeps U+001C, unlike str.strip."""
    key, tx, je = await scene(session, tenant, -1010)
    monkeypatch.setattr(actions, "match_pairs", Recorder())
    bom = await book_residual_and_link(session, tenant.company_id, tenant.user_id, key, {**body(tx, je), "description": "\ufeff "}, dry_run=True)
    assert bom is not None and bom["would_book"]["description"] == "Bankavgift: Faktura 1234"
    sep = await book_residual_and_link(session, tenant.company_id, tenant.user_id, key, {**body(tx, je), "description": "\x1c"}, dry_run=True)
    assert sep is not None and sep["would_book"]["description"] == "\x1c"

  async def test_links_first_then_books_the_residual_then_anchors_it_through_the_junction(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    key, tx, je = await scene(session, tenant, -1010)
    order: list[str] = []
    real_match, real_create = actions.match_pairs, engine.create_journal_entry

    async def match(*args: Any, **kwargs: Any) -> Any:
      order.append("match")
      assert args[4] == {"pairs": [{"external_ids": [tx], "journal_entry_ids": [je]}]} and kwargs["dry_run"] is False
      return await real_match(*args, **kwargs)

    async def create(*args: Any, **kwargs: Any) -> Any:
      order.append("book")
      return await real_create(*args, **kwargs)

    monkeypatch.setattr(actions, "match_pairs", match)
    monkeypatch.setattr(engine, "create_journal_entry", create)
    result = await book_residual_and_link(session, tenant.company_id, tenant.user_id, key, body(tx, je))
    assert result is not None and result["dry_run"] is False
    assert result["residual_amount"] == Decimal(-10)
    assert order == ["match", "book"]
    assert (await tx_row(session, UUID(tx)))["journal_entry_id"] == je

    residual_id = result["residual_journal_entry_id"]
    booked = (
      (await session.execute(text("SELECT fiscal_period_id, entry_date, source_type, status FROM journal_entries WHERE id = :id"), {"id": residual_id}))
      .mappings()
      .one()
    )
    assert (booked["fiscal_period_id"], booked["entry_date"], booked["source_type"]) == (tenant.fiscal_period_id, ON, "manual")
    anchor = (
      await session.execute(
        text("SELECT allocated_amount, role, link_basis FROM transaction_voucher_links WHERE transaction_id = :t AND journal_entry_id = :je"),
        {"t": tx, "je": residual_id},
      )
    ).one()
    assert (anchor[0], anchor[1], anchor[2]) == (Decimal(-10), "other", "user_created")

  async def test_hands_the_link_the_residual_as_the_overrun_of_the_verifikats_bank_leg(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The bankLegOverrun half of the case above: the row (-1010) takes the 10 kr fee beyond the verifikat's -1000, and
    the residual verifikat booked in the same act explains it (GitHub #3507)."""
    key, tx, je = await scene(session, tenant, -1010)
    match = Recorder(MatchPairsResult(dry_run=False, applied=[{"external_id": tx, "journal_entry_id": je}], skipped=[], considered=1))
    monkeypatch.setattr(actions, "match_pairs", match)
    await book_residual_and_link(session, tenant.company_id, tenant.user_id, key, body(tx, je))
    [(args, kwargs)] = match.calls
    assert args[3:] == (key, {"pairs": [{"external_ids": [tx], "journal_entry_ids": [je]}]})
    assert kwargs == {"dry_run": False, "bank_leg_overrun": Decimal(-10)}

  async def test_refuses_a_zero_residual_a_residual_above_the_cap_and_a_kind_in_the_wrong_direction(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    match = Recorder()
    monkeypatch.setattr(actions, "match_pairs", match)
    for tx_amount, net, code in ((-1000, -1000, "RESIDUAL_ZERO"), (-9000, -1000, "RESIDUAL_TOO_LARGE"), (1005, 1000, "RESIDUAL_DIRECTION")):
      async with session.begin_nested() as nested:
        key, tx, je = await scene(session, tenant, tx_amount, net)
        # The bank received MORE than booked on the last one: a bank fee (expense) is the wrong kind.
        with pytest.raises(ReconciliationResidualError) as refused:
          await book_residual_and_link(session, tenant.company_id, tenant.user_id, key, body(tx, je))
        assert refused.value.code == code
        await nested.rollback()
    assert match.calls == []

  async def test_books_interest_income_on_the_income_side_when_the_bank_received_more(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    key, tx, je = await scene(session, tenant, "1002.5", 1000)
    result = await book_residual_and_link(session, tenant.company_id, tenant.user_id, key, body(tx, je, "interest_income"), dry_run=True)
    assert result is not None and result["dry_run"] is True
    assert result["would_book"]["residual_amount"] == Decimal("2.5")
    assert result["would_book"]["lines"] == [
      {"account_number": "1930", "debit_amount": Decimal("2.5"), "credit_amount": 0},
      {"account_number": "8310", "debit_amount": 0, "credit_amount": Decimal("2.5")},
    ]

  async def test_undoes_the_links_when_the_residual_booking_is_refused(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    key, tx, je = await scene(session, tenant, -1010)
    unmatch = Recorder()
    real_unmatch = actions.unmatch_link

    async def recorded_unmatch(*args: Any, **kwargs: Any) -> Any:
      await unmatch(*args, **kwargs)
      return await real_unmatch(*args, **kwargs)

    monkeypatch.setattr(engine, "create_journal_entry", Recorder(RuntimeError("Perioden är låst")))
    monkeypatch.setattr(actions, "unmatch_link", recorded_unmatch)
    with pytest.raises(RuntimeError, match="låst"):
      await book_residual_and_link(session, tenant.company_id, tenant.user_id, key, body(tx, je))
    assert [call[0][1:] for call in unmatch.calls] == [(tenant.company_id, tenant.user_id, key, tx)]
    assert (await tx_row(session, UUID(tx)))["journal_entry_id"] is None

  async def test_reports_a_failed_link_without_booking_anything(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    key, tx, je = await scene(session, tenant, -1010)
    skipped = {"pair": {"external_ids": [tx], "journal_entry_ids": [je]}, "code": "PAIR_NOT_CLOSED", "message": "Verifikationen saknar rad på 1930"}
    monkeypatch.setattr(actions, "match_pairs", Recorder(MatchPairsResult(dry_run=False, applied=[], skipped=[skipped], considered=1)))
    create = Recorder()
    monkeypatch.setattr(engine, "create_journal_entry", create)
    with pytest.raises(ReconciliationResidualError) as refused:
      await book_residual_and_link(session, tenant.company_id, tenant.user_id, key, body(tx, je))
    assert (refused.value.code, refused.value.message) == ("RESIDUAL_LINK_FAILED", "Verifikationen saknar rad på 1930")
    assert create.calls == []


class TestResidualBusinessEvent:
  """residualBusinessEvent, which residual.test.ts does not cover on its own; the engine-input suite's event cases wait
  for the posting port (bookkeeping.api.18), so mappingVersion is replaced here."""

  async def test_names_the_bank_line_the_category_and_the_direction_of_what_was_booked(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(posting_port, "mapping_version", lambda name: f"v:{name}")
    event = residual_business_event(
      kind="bank_fee", transaction_id="tx-1", entry_date="2026-06-01", residual=Decimal(-10), link_basis={"link_basis": "user_created", "link_evidence": None}
    )
    assert event == {
      "kind": "ledger.manual",
      "category": "expense.bank_fees",
      "occurredOn": "2026-06-01",
      "subject": {"type": "transaction", "id": "tx-1"},
      "currency": "SEK",
      "amount": Decimal(10),
      "amountSek": Decimal(10),
      "evidence": {"direction": "out", "link_basis": "user_created"},
      "pendingOperationId": None,
      "mappingVersion": "v:reconciliationResidual",
      "jurisdiction": "SE",
    }

  async def test_carries_the_pending_operation_that_booked_it_and_no_category_for_rounding(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(posting_port, "mapping_version", lambda name: name)
    evidence = {"pending_operation_id": "op-1"}
    event = residual_business_event(
      kind="rounding", transaction_id="tx-1", entry_date="2026-06-01", residual=Decimal("0.4"), link_basis={"link_basis": "agent", "link_evidence": evidence}
    )
    assert (event["category"], event["pendingOperationId"], event["evidence"]) == (
      None,
      "op-1",
      {"direction": "in", "link_basis": "agent", "link_evidence": evidence},
    )
