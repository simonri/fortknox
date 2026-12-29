"""Ports of src/lib/bolaget/owner-tax/__tests__/reconcile-note.test.ts (6) and ledger.test.ts (3): the owner loan register against the
ledger, the balances it is held against, and the ÅRL 5:18 note."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import structlog
from api.accounts import account_balance
from api.bookkeeping.fiscal_year_service import OperationContext
from api.corporate.owner_tax.arl_note import build_board_loans_note
from api.corporate.owner_tax.ledger import loan_account_balances
from api.corporate.owner_tax.reconcile import reconcile_loan_accounts

YEAR_END = "2026-12-31"


def loan(**over: Any) -> dict[str, Any]:
  row = {"id": "loan-1", "kind": "loan", "account": "2893", "outstanding": Decimal(200_000), "status": "active", "start_date": "2026-03-01"}
  return {**row, "repaid_on": None, **over}


class TestReconcileLoanAccounts:
  def test_a_loan_from_an_owner_on_2893_matches_the_credit_balance_in_the_ledger(self) -> None:
    (row,) = reconcile_loan_accounts([loan()], {"2893": Decimal(-200_000)}, YEAR_END)
    matched = {"account": "2893", "register_amount": 200_000, "ledger_amount": 200_000, "difference": 0, "matches": True}
    assert row == {**matched, "owner_loan_ids": ["loan-1"]}

  def test_a_loan_to_an_owner_on_1685_reads_the_debit_balance_a_difference_is_reported_not_corrected(self) -> None:
    (row,) = reconcile_loan_accounts([loan(account="1685", outstanding=Decimal(50_000))], {"1685": Decimal(30_000)}, YEAR_END)
    assert (row["register_amount"], row["ledger_amount"], row["difference"], row["matches"]) == (50_000, 30_000, -20_000, False)

  def test_sums_the_loans_on_one_account_leaves_out_securities_repaid_loans_and_loans_not_yet_started(self) -> None:
    loans = [
      loan(),
      loan(id="loan-2", outstanding=Decimal(100_000)),
      loan(id="loan-3", outstanding=Decimal(0), status="repaid", repaid_on="2026-06-30"),
      loan(id="loan-4", start_date="2027-01-15", outstanding=Decimal(999)),
      loan(id="sec-1", kind="security", account=None, outstanding=Decimal(75_000)),
      loan(id="loan-5", account="2393", status="repaid", repaid_on="2026-02-01", outstanding=Decimal(0), start_date="2025-01-01"),
    ]
    old, current = reconcile_loan_accounts(loans, {"2893": Decimal(-300_000), "2393": Decimal(-10_000)}, YEAR_END)
    left = {"account": "2393", "register_amount": 0, "ledger_amount": 10_000, "difference": 10_000, "matches": False, "owner_loan_ids": []}
    assert old == left
    owed = {"account": "2893", "register_amount": 300_000, "ledger_amount": 300_000, "difference": 0, "matches": True}
    assert current == {**owed, "owner_loan_ids": ["loan-1", "loan-2"]}

  def test_a_ledger_read_that_failed_is_unknown_never_a_match(self) -> None:
    (row,) = reconcile_loan_accounts([loan()], {"2893": None}, YEAR_END)
    assert (row["ledger_amount"], row["difference"], row["matches"]) == (None, None, None)


class TestBuildBoardLoansNote:
  def test_no_loan_or_security_to_the_board_or_vd_no_note(self) -> None:
    note = build_board_loans_note(YEAR_END, [])
    assert (note["applicable"], note["text_sv"], note["categories"]) == (False, None, [])

  def test_amounts_per_category_with_interest_and_terms_no_names(self) -> None:
    terms = "Amorteras månadsvis."
    note = build_board_loans_note(
      YEAR_END,
      [
        {"kind": "loan", "amount": Decimal(50_000), "interest_rate": Decimal("3.5"), "terms": terms, "category": "ceo"},
        {"kind": "loan", "amount": Decimal(20_000), "interest_rate": None, "terms": None, "category": "board"},
        {"kind": "security", "amount": Decimal(100_000), "interest_rate": None, "terms": None, "category": "board"},
      ],
    )
    assert note["applicable"] is True
    totals = [(c["category"], c["loans_total"], c["securities_total"]) for c in note["categories"]]
    assert totals == [("board", 20_000, 100_000), ("ceo", 50_000, 0)]
    text = note["text_sv"] or ""
    assert "lån till styrelseledamöter och styrelsesuppleanter med sammanlagt 20 000 kr" in text
    assert "ställt säkerhet för styrelseledamöter och styrelsesuppleanter med sammanlagt 100 000 kr" in text
    vd = "verkställande direktör och vice verkställande direktör med sammanlagt 50 000 kr: 50 000 kr"
    assert f"{vd} (räntesats 3,5 %, villkor: Amorteras månadsvis)" in text


class TestLoanAccountBalances:
  """The one balance reader (account_balance_through, tested on real rows in the ledger module) answers as the TS mocked it."""

  @pytest.fixture
  def ctx(self) -> OperationContext:
    return OperationContext(session=None, company_id=uuid4(), user_id=uuid4(), log=structlog.get_logger())  # type: ignore[arg-type]

  @staticmethod
  def reads(monkeypatch: pytest.MonkeyPatch, balances: dict[str, Any]) -> list[tuple[str, str]]:
    calls = []

    async def fake(_session: Any, _company_id: Any, account: str, day: str) -> Any:
      calls.append((account, day))
      if isinstance(balances[account], Exception):
        raise balances[account]
      return balances[account]

    monkeypatch.setattr(account_balance, "account_balance_through", fake)
    return calls

  @pytest.mark.asyncio
  async def test_reads_each_account_once_on_the_day_asked_through_the_shared_reader(self, ctx: OperationContext, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = self.reads(monkeypatch, {"2893": Decimal(-50_000), "1685": Decimal(12_000)})
    balances = await loan_account_balances(ctx, ["2893", "1685", "2893"], "2026-11-12")
    assert list(balances.items()) == [("2893", -50_000), ("1685", 12_000)]
    assert calls == [("2893", "2026-11-12"), ("1685", "2026-11-12")]

  @pytest.mark.asyncio
  async def test_answers_none_for_an_account_whose_balance_cannot_be_read_and_keeps_the_others(
    self, ctx: OperationContext, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    timeout = RuntimeError("Kunde inte läsa ingående balans: statement timeout")
    self.reads(monkeypatch, {"2893": timeout, "1685": None, "2350": Decimal(0)})
    balances = await loan_account_balances(ctx, ["2893", "1685", "2350"], "2026-11-12")
    assert list(balances.items()) == [("2893", None), ("1685", None), ("2350", 0)]

  @pytest.mark.asyncio
  async def test_reads_nothing_for_no_accounts(self, ctx: OperationContext, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = self.reads(monkeypatch, {})
    assert await loan_account_balances(ctx, [], "2026-11-12") == {}
    assert calls == []
