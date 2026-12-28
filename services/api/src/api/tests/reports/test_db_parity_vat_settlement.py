"""The momsredovisning proposal against Node (record_reports_vat_settlement.py): 160 generated companies written to the database,
two or three periods of each. Accounted's in-memory company was told which verifikat are momsredovisningar by shape; here the
real SQL finds them."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from api.invoices import service as invoices_service
from api.reports.vat_settlement import balance_left_to_clear, build_vat_settlement_proposal, rest_left_to_clear
from api.reports.vat_settlement_booking import proposal_fingerprint, vat_settlement_source_id
from api.reports.vat_settlement_match import settles_period
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff
from api.tests.parties.owner_fakes import fake_if_stubbed
from api.tests.reports.conftest import Books
from sqlalchemy import text

CASES = load_parity("reports/vat_settlement.expected.json.gz").cases
REST = load_parity("reports/vat_rest_left.expected.json.gz").cases
RECORDED_COMPANY = "00000000-0000-4000-8000-00000000c0de"

_ENTRY = text("""
  INSERT INTO journal_entries
    (id, user_id, company_id, fiscal_period_id, entry_date, status, source_type, voucher_series, voucher_number, description, reverses_id)
  VALUES
    (CAST(:id AS uuid), :u, :c, CAST(:fiscal_period_id AS uuid), :day, :status, :source_type, 'A', :voucher_number, :description,
     CAST(:reverses_id AS uuid))
""")
_LINE = text("""
  INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency)
  VALUES (CAST(:entry AS uuid), :account_number, :debit, :credit, 'SEK')
""")


async def store(books: Books, ledger: dict[str, Any]) -> None:
  """The company's year, chart and verifikat, written past the triggers."""
  session, company = books.session, {"c": books.company_id}
  for table in ("chart_of_accounts", "fiscal_periods"):
    await session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), company)
  await books.settings(bookkeeping_locked_through=ledger["lockedThrough"])
  await books.accounts(**{f"k{row['account_number']}": row["account_name"] for row in ledger["chart"]})
  for year in ledger["fiscalPeriods"]:
    await books.insert("fiscal_periods", name=year["period_start"][:4], **year)
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  owner = {"u": books.user_id, **company}
  await session.execute(
    _ENTRY,
    [{"status": "posted", "reverses_id": None, **e, "day": date.fromisoformat(e["entry_date"]), **owner} for e in ledger["entries"]],
  )
  await session.execute(_LINE, [{"entry": e["id"], **line} for e in ledger["entries"] for line in e["lines"]])
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), company)


async def differences(books: Books, case: ParityCase) -> list[str]:
  ledger, periods = case.args
  await store(books, ledger)
  found = []
  for asked, expected in zip(periods, case.result, strict=True):
    proposal = await build_vat_settlement_proposal(books.session, books.company_id, *asked)
    made = {
      "proposal": proposal,
      "fingerprint": proposal_fingerprint(proposal),
      "sourceId": vat_settlement_source_id(RECORDED_COMPANY, proposal["period"]),
    }
    found += [f"{asked} {difference}" for difference in parity_diff(made, expected, signed_zero=False)]
  return found


@pytest.mark.asyncio
@pytest.mark.parametrize("cases", [list(enumerate(CASES))[start : start + 20] for start in range(0, len(CASES), 20)], ids=lambda cases: f"from {cases[0][0]}")
async def test_the_proposal_is_accounteds(books: Books, monkeypatch: pytest.MonkeyPatch, cases: list[tuple[int, ParityCase]]) -> None:
  async def no_invoices(*_: Any) -> list[Any]:
    return []

  fake_if_stubbed(monkeypatch, invoices_service, "vat_invoice_deferral_shares", no_invoices)
  found = {}
  for number, case in cases:
    async with books.session.begin_nested() as savepoint:
      if diffs := await differences(books, case):
        found[number] = diffs
      await savepoint.rollback()
  assert found == {}


def test_what_is_left_to_clear_is_accounteds() -> None:
  for case in REST:
    rows = [{key: value if key == "natural" else Decimal(value) for key, value in row.items()} for row in case.args[0]]
    made = {"alone": [balance_left_to_clear(**row) for row in rows], "together": rest_left_to_clear(rows)}  # type: ignore[arg-type]
    assert parity_diff(made, case.result, signed_zero=False) == [], rows


def test_settles_a_period_as_accounted_also_a_krona_apart() -> None:
  for case in load_parity("reports/vat_settles_period.expected.json.gz").cases:
    settlement, period = ({key: Decimal(value) for key, value in side.items()} for side in case.args)
    assert settles_period(settlement, period) is case.result, case.args  # type: ignore[arg-type]
