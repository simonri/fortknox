"""The unexplained checks where the recorded scenarios (test_db_parity_unexplained_checks.py) do not reach: a failed read
is a refusal, never a zero and never ok (refusals.test.ts: "an unreadable source is SOURCE_FAILED"), one bank account
on two rows is one balance (checks.test.ts), a period or an account role the books do not have, and the shared
sentences. reconciliation.api.06 ports the suites' registry cases."""

from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import pytest
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.unexplained.checks import bank_balance, reskontra
from api.reconciliation.unexplained.checks.bank_balance import BANK_BALANCE_VS_BANK
from api.reconciliation.unexplained.checks.reskontra import PAYABLES_VS_LEDGER, RECEIVABLES_VS_LEDGER
from api.reconciliation.unexplained.checks.skattekonto import SKATTEKONTO_VS_SKATTEVERKET
from api.reconciliation.unexplained.shared import CompanyFacts, kronor, role_accounts, sort_items, status_for, sum_ore
from api.reconciliation.unexplained.types import CHECK_IDS, CheckContext, CheckItem, is_check_id
from api.reports import general_ledger
from api.reports import service as reports
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.rows import failing_statements, raise_db_error
from api.tests.reconciliation.unexplained_world import CA_1930, CA_1940, CO, FP, answer_reports, insert_world
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TIMEOUT = ("canceling statement due to statement timeout", "57014")
DENIED = ("permission denied for table invoices", "42501")


def failing(session: AsyncSession, message: str, code: str) -> Callable[..., Awaitable[Any]]:
  async def fail(*_args: Any, **_kwargs: Any) -> Any:
    await raise_db_error(session, message, code)

  return fail


async def session_works(session: AsyncSession) -> bool:
  return (await session.execute(text("SELECT 1"))).scalar_one() == 1


@pytest.mark.asyncio
class TestCannotCheckNeverOk:
  @pytest.mark.parametrize(("error", "retryable"), [(DENIED, False), (TIMEOUT, True)])
  async def test_an_unreadable_source_is_source_failed_retryable_only_when_transient(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, error: tuple[str, str], retryable: bool
  ) -> None:
    ctx = await insert_world(session)
    answer_reports(monkeypatch)
    monkeypatch.setattr(reports, "generate_ar_reconciliation", failing(session, *error))
    monkeypatch.setattr(reports, "generate_supplier_reconciliation", failing(session, *error))
    monkeypatch.setattr(reports, "generate_trial_balance", failing(session, *error))
    monkeypatch.setattr(skattekonto, "get_skattekonto_reconciliation_status", failing(session, *error))

    again = " Försök igen om en stund." if retryable else ""
    for check, report in (
      (RECEIVABLES_VS_LEDGER, "Kundreskontrans avstämning"),
      (PAYABLES_VS_LEDGER, "Leverantörsreskontrans avstämning"),
      (BANK_BALANCE_VS_BANK, "Balansräkningen"),
      (SKATTEKONTO_VS_SKATTEVERKET, "Skattekontots avstämning"),
    ):
      run = (await check.run(ctx))[0]
      assert (run["status"], run["difference"]) == ("cannot_check", None)
      assert run["refusal"] is not None
      assert (run["refusal"]["code"], run["refusal"]["retryable"], run["refusal"]["details"]) == ("SOURCE_FAILED", retryable, {"report": report})
      assert run["summary_sv"] == f"Underlaget ({report}) gick inte att läsa, så kontrollen kunde inte köras.{again}"
      assert await session_works(session)

  async def test_an_unreadable_cash_account_register(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = await insert_world(session)
    answer_reports(monkeypatch)

    async with failing_statements(session, r"FROM cash_accounts", *TIMEOUT):
      runs = await BANK_BALANCE_VS_BANK.run(ctx)

    assert [(r["subject"], r["refusal"] and r["refusal"]["code"]) for r in runs] == [({"kind": "company"}, "SOURCE_FAILED")]
    assert await session_works(session)

  async def test_a_failed_ledger_read_of_the_skattekonto_is_no_balance(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = await insert_world(session, "skattekonto_ok")
    answer_reports(monkeypatch, "skattekonto_ok")
    monkeypatch.setattr(skattekonto, "find_opening_balance_floor", failing(session, *TIMEOUT))

    run = (await SKATTEKONTO_VS_SKATTEVERKET.run(ctx))[0]

    assert (run["status"], run["as_of"], run["difference"]) == ("cannot_check", "2026-06-30", None)
    assert run["refusal"] is not None
    assert (run["refusal"]["code"], run["refusal"]["retryable"]) == ("SOURCE_FAILED", True)
    assert [s["amount"] for s in run["sides"]] == [Decimal(5000), None]

  async def test_no_fiscal_period_covering_today(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    await insert_world(session)
    answer_reports(monkeypatch)
    run = (await RECEIVABLES_VS_LEDGER.run(CheckContext(session, CO, "2027-02-01")))[0]
    assert run["refusal"] is not None
    assert (run["refusal"]["code"], run["refusal"]["details"]) == ("NO_FISCAL_PERIOD", {"date": "2027-02-01"})

  @pytest.mark.parametrize("check", [RECEIVABLES_VS_LEDGER, PAYABLES_VS_LEDGER])
  async def test_a_country_whose_pack_has_no_account_for_the_role_is_refused_never_read_off_bas(self, session: AsyncSession, check: Any) -> None:
    ctx = CheckContext(session, CO, "2026-10-16", facts=CompanyFacts("NO", "NOK", "accrual", True))
    run = (await check.run(ctx))[0]
    assert (run["refusal"]["code"], run["refusal"]["details"]["jurisdiction"]) == ("ACCOUNT_ROLE_UNAVAILABLE", "NO")

  async def test_an_explanation_of_a_cannot_check_result_is_empty(self, session: AsyncSession) -> None:
    ctx = CheckContext(session, CO, "2026-10-16", facts=CompanyFacts("SE", "SEK", "cash", True))
    run = (await RECEIVABLES_VS_LEDGER.run(ctx))[0]
    assert await RECEIVABLES_VS_LEDGER.explain(ctx, run) == {"parts": [], "items": [], "residual": None, "reconciles": False}


@pytest.mark.asyncio
class TestBankBalance:
  async def test_one_bank_account_on_two_rows_is_one_balance_on_the_row_with_the_bookkeeping_history(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ctx = await insert_world(session)
    answer_reports(monkeypatch)
    await session.execute(
      text("""
        INSERT INTO cash_accounts (company_id, name, ledger_account, currency, iban, enabled, source, balance, balance_updated_at, created_at)
        SELECT company_id, name, '1941', currency, iban, enabled, source, balance, balance_updated_at, created_at + interval '1 day'
        FROM cash_accounts WHERE id = :id
      """),
      {"id": CA_1930},
    )

    runs = await BANK_BALANCE_VS_BANK.run(ctx)

    assert [r["subject"]["cash_account_id"] for r in runs] == [CA_1930, CA_1940]

  async def test_a_list_cut_at_its_cap_says_so(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = await insert_world(session, "unbooked_bank_row")
    answer_reports(monkeypatch, "unbooked_bank_row")
    monkeypatch.setattr(bank_balance, "MAX_UNBOOKED_ROWS", 1)
    breakdown = await BANK_BALANCE_VS_BANK.explain(ctx, (await BANK_BALANCE_VS_BANK.run(ctx))[0])
    assert breakdown["reconciles"] is True
    assert breakdown["note"] == "Only the first 1 unbooked transactions were read."


@pytest.mark.asyncio
class TestEntryRoots:
  async def test_a_correction_is_followed_back_at_most_max_root_depth_links(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """A chain of corrections of an invoice verifikat: one within reach of it is the register's, one beyond is listed."""
    ctx = await insert_world(session)
    answer_reports(monkeypatch)
    chain = [f"e0000000-0000-4000-8000-0000000009{n:02d}" for n in range(reskontra.MAX_ROOT_DEPTH + 1)]
    for n, entry_id in enumerate(chain):
      await session.execute(
        text("""
          INSERT INTO journal_entries
            (id, user_id, company_id, fiscal_period_id, voucher_number, entry_date, description, source_type, status, correction_of_id)
          SELECT :id, created_by, id, :fp, 0, DATE '2026-02-12', 'Rättelse', 'correction', 'draft', :parent FROM companies WHERE id = :c
        """),
        {"id": entry_id, "fp": FP, "c": CO, "parent": chain[n - 1] if n else "e0000000-0000-4000-8000-000000000001"},
      )

    def line(entry_id: str) -> dict[str, Any]:
      return {
        "journal_entry_id": entry_id,
        "source_type": "correction",
        "voucher_series": "A",
        "voucher_number": 1,
        "date": "2026-02-12",
        "description": "Rättelse",
        "debit": Decimal(1),
        "credit": Decimal(0),
      }

    lines = [line(entry_id) for entry_id in chain]
    huvudbok = {"accounts": [{"account_number": "1510", "opening_balance": Decimal(0), "lines": lines}]}
    monkeypatch.setattr(general_ledger, "generate_general_ledger", Recorder(huvudbok))

    breakdown = await RECEIVABLES_VS_LEDGER.explain(ctx, (await RECEIVABLES_VS_LEDGER.run(ctx))[0])

    assert [i["journal_entry_id"] for i in breakdown["items"] if i["part"] == "ledger_without_invoice"] == [chain[-1]]


class TestShared:
  def test_the_ids_are_public_and_fixed(self) -> None:
    assert CHECK_IDS == (
      "receivables_vs_ledger",
      "payables_vs_ledger",
      "bank_balance_vs_bank",
      "skattekonto_vs_skatteverket",
      "vat_declared_not_settled",
      "unbooked_bank_lines_overdue",
    )
    assert is_check_id("bank_balance_vs_bank")
    assert not is_check_id("bank")
    assert not is_check_id(None)

  def test_half_an_ore_is_ok_and_an_ore_is_not(self) -> None:
    tolerance = Decimal("0.005")
    assert [status_for(Decimal(d), tolerance) for d in ("0", "0.005", "-0.005", "0.01", "-0.01")] == ["ok", "ok", "ok", "unexplained", "unexplained"]

  def test_kronor_and_sums(self) -> None:
    assert kronor(Decimal("12345.67")) == "12\u00a0345,67 kr"
    assert sum_ore([Decimal("0.1"), Decimal("0.2"), Decimal("0.005")]) == Decimal("0.31")
    assert sum_ore([]) == 0

  def test_roles_resolve_in_order(self) -> None:
    assert role_accounts(CompanyFacts("SE", "SEK", "accrual", True), ["accounts_receivable", "rot_rut_receivable"]) == (["1510", "1513"], None)

  @pytest.mark.asyncio
  async def test_items_sort_by_date_then_label_as_the_servers_locale_does(self, session: AsyncSession) -> None:
    def item(on: str | None, label: str) -> CheckItem:
      return {"part": "p", "item_type": "invoice", "handle": None, "date": on, "label": label, "amount": Decimal(0)}

    items = [item("2026-01-02", "a"), item("2026-01-01", "zeta"), item("2026-01-01", "Ändring"), item("2026-01-01", "beta"), item(None, "sist")]
    ordered = await sort_items(CheckContext(session, CO, "2026-10-16"), items)
    assert [i["label"] for i in ordered] == ["sist", "Ändring", "beta", "zeta", "a"]
