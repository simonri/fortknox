"""Port of src/lib/reports/__tests__/bokslutsbilagor.test.ts over one company's books: a bank account, the kundfordringar and a
loan. The checklist is closing's (a stub until closing.api.04) and faked, as Accounted's test did. The report over seeded years is
held to Accounted's in tests/parity/reports/test_parity_bokslutsbilagor.py."""

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from api.closing import service as closing
from api.reconciliation import accounts, attachments_store, manual_reconciliation, signoff_store
from api.reports import bokslutsbilagor
from api.reports.bokslutsbilagor import generate_bokslutsbilagor
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

BANK_ID = "11111111-1111-4111-8111-111111111111"
SIGNER = "00000000-0000-4000-8000-000000000001"
BANK_SIGNER = "00000000-0000-4000-8000-000000000002"
SIGNED_AT = "2027-01-10T08:00:00+00:00"


def file(name: str, digest: str, **removed: Any) -> dict[str, Any]:
  return {
    "account_key": "manual:2350",
    "through_date": "2026-12-31",
    "file_name": name,
    "mime_type": "application/pdf",
    "size_bytes": 100,
    "storage_bucket": "documents",
    "storage_path": name,
    "sha256": digest * 32,
    "uploaded_by": SIGNER,
    "uploaded_at": "2027-01-09T08:00:00+00:00",
    **removed,
  }


@pytest.fixture(autouse=True)
def checklist(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  item = {"key": "inventory_valued", "group": "vardering", "label_sv": "Varulager", "label_en": "Inventory", "effective_state": "done"}
  items = [{**item, "note": None, "done_by": SIGNER, "done_at": "2027-01-06T08:00:00Z"}]

  async def build(*_args: Any, accounts: Any, **_options: Any) -> dict[str, Any]:
    # As closing's: a read it awaits.
    mock.read = await accounts
    return {"items": items, "summary": {"total": 1, "done": 1, "not_applicable": 0, "open": 0}}

  mock = AsyncMock(side_effect=build)
  monkeypatch.setattr(closing, "build_bokslut_checklist", mock)
  return mock


@pytest_asyncio.fixture
async def year(books: Books) -> Books:
  """1930 signed in November, 1510 with 11 500 of its 12 000 in open invoices, 2350 signed on the balansdag with two files."""
  await books.session.execute(text("UPDATE companies SET org_number = '5577889909' WHERE id = :c"), {"c": books.company_id})
  await books.session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c"), {"c": books.company_id})
  await books.accounts(k1930="Företagskonto", k1510="Kundfordringar", k2350="Banklån")
  await books.insert("cash_accounts", id=BANK_ID, name="Företagskonto", ledger_account="1930", currency="SEK", enabled=True, is_primary=True)
  opening = await books.verifikat(
    "2026-01-01", ("1930", 50_000, 0), ("1510", 8_000, 0), ("2350", 0, 260_000), ("3001", 202_000, 0), source_type="opening_balance"
  )
  await books.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": opening, "p": books.period_id})
  await books.verifikat("2026-05-01", ("1930", 12_000, 0), ("1510", 4_000, 0), ("2350", 10_000, 0), ("3001", 0, 26_000))
  await books.invoice(await books.customer(), "1", 11_500)
  bank = {"account_key": f"bank:{BANK_ID}", "through_date": "2026-11-30", "external_balance": 61_000, "ledger_balance": 61_000, "signed_by": BANK_SIGNER}
  loan = {"account_key": "manual:2350", "through_date": "2026-12-31", "external_balance": -250_000, "ledger_balance": -250_000, "signed_by": SIGNER}
  await books.insert("account_reconciliations", **bank, unexplained_difference=0, signed_at=SIGNED_AT)
  await books.insert("account_reconciliations", **loan, unexplained_difference=0, signed_at=SIGNED_AT, note="Enligt engagemangsbesked")
  await books.insert("account_reconciliation_attachments", **file("engagemangsbesked.pdf", "ab"))
  removed = {"removed_at": "2027-01-09T09:00:00+00:00", "removed_by": SIGNER, "removed_reason": "fel fil", "uploaded_at": "2027-01-09T08:30:00+00:00"}
  await books.insert("account_reconciliation_attachments", **{**file("fel.pdf", "cd"), **removed})
  return books


def spied(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> AsyncMock:
  mock = AsyncMock(wraps=getattr(module, name))
  monkeypatch.setattr(module, name, mock)
  return mock


async def emails(ids: list[str]) -> dict[str, str]:
  return {id_: f"u{id_[-1]}@example.se" for id_ in ids}


class TestGenerateBokslutsbilagor:
  async def test_builds_one_bilaga_per_account_from_the_snapshot_the_sign_offs_the_specification_and_the_files(self, year: Books, checklist: AsyncMock) -> None:
    report = await generate_bokslutsbilagor(
      year.session, year.company_id, str(year.period_id), user_id=year.user_id, app_version="1.2.3", resolve_user_labels=emails
    )
    assert report is not None
    assert report["company"] == {"name": "Testbolaget AB", "org_number": "5577889909"}
    assert [a["account_number"] for a in report["accounts"]] == ["1930", "1510", "2350"]
    bank, receivables, loan = report["accounts"]

    # Signed, but not on the balansdag: flagged, and the outside balance of the balansdag is unknown.
    assert (bank["closing_balance"], bank["external_balance"], bank["difference"]) == (62_000, None, None)
    signed = bank["signoff"]
    assert (signed["on_balansdag"], signed["through_date"], signed["signed_by_label"]) == (False, "2026-11-30", "u2@example.se")
    # The system's specification against the booked balance.
    assert (receivables["external_balance"], receivables["closing_balance"], receivables["difference"]) == (11_500, 12_000, 500)
    assert (receivables["external_label_sv"], receivables["signoff"]) == ("Kundreskontra, öppna fakturor", None)
    # The balance stated at the balansdag sign-off, one active file and one removed.
    assert (loan["opening_balance"], loan["movement"], loan["closing_balance"]) == (-260_000, 10_000, -250_000)
    assert (loan["external_balance"], loan["difference"]) == (-250_000, 0)
    signed = loan["signoff"]
    assert (signed["on_balansdag"], signed["note"], signed["signed_by_label"]) == (True, "Enligt engagemangsbesked", "u1@example.se")
    assert [(a["file_name"], a["removed_at"] is not None) for a in loan["attachments"]] == [("engagemangsbesked.pdf", False), ("fel.pdf", True)]

    assert report["summary"] == {"accounts": 3, "signed_on_balansdag": 1, "signed_other_date": 1, "unsigned": 1, "attachments": 1}
    [item] = report["checklist"]["items"]
    assert (item["key"], item["state"], item["done_by_label"]) == ("inventory_valued", "done", "u1@example.se")
    assert report["app_version"] == "1.2.3"
    # The checklist gets the pärm's own account list instead of reading it again.
    checklist.assert_awaited_once()
    [call] = checklist.await_args_list
    assert call.args == (year.session, year.company_id, year.user_id, str(year.period_id))
    assert [a["account_number"] for a in checklist.read] == ["1930", "1510", "2350"]
    assert set(call.kwargs) == {"accounts"}

  async def test_reads_the_reconciliation_for_the_year_each_read_once(self, year: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = spied(monkeypatch, accounts, "list_reconciliation_accounts")
    balances = spied(monkeypatch, manual_reconciliation, "load_balance_sheet_snapshot")
    specifications = spied(monkeypatch, manual_reconciliation, "load_specification_amounts")
    latest = AsyncMock(return_value={})
    files = spied(monkeypatch, attachments_store, "list_attachment_rows_in_range")
    monkeypatch.setattr(signoff_store, "get_latest_signoffs", latest)
    await generate_bokslutsbilagor(year.session, year.company_id, str(year.period_id), user_id=year.user_id)

    balances.assert_awaited_once_with(year.session, year.company_id, "2026-12-31")
    [call] = listed.await_args_list
    snapshot = call.kwargs["balance_sheet"]
    # The list's manual accounts are computed on the pärm's own snapshot.
    assert snapshot.rows["2350"]["closing_balance"] == Decimal(-250_000)
    listed.assert_awaited_once_with(year.session, year.company_id, today="2026-12-31", window_from="2026-01-01", window_to="2026-12-31", balance_sheet=snapshot)
    files.assert_awaited_once_with(year.session, year.company_id, "2026-01-01", "2026-12-31", include_removed=True)
    # Only the manual accounts with a system specification: 1510, not the bank's 1930 or the loan.
    assert specifications.await_args_list[-1].args == (year.session, year.company_id, snapshot, {"1510"})
    # The list asked for the same accounts of the same snapshot: one read answers both.
    assert len(snapshot.specification_reads) == 1

  async def test_without_a_user_the_checklist_skips_the_readiness_and_a_foreign_period_is_none(self, year: Books, checklist: AsyncMock) -> None:
    await generate_bokslutsbilagor(year.session, year.company_id, str(year.period_id))
    [call] = checklist.await_args_list
    assert call.args == (year.session, year.company_id, "", str(year.period_id))
    assert (call.kwargs["readiness"], len(checklist.read)) == (None, 3)
    assert await generate_bokslutsbilagor(year.session, year.company_id, str(uuid4())) is None

  async def test_survives_a_failed_snapshot_sign_off_or_attachment_read(self, year: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = await accounts.list_reconciliation_accounts(year.session, year.company_id, window_from="2026-01-01", window_to="2026-12-31")
    monkeypatch.setattr(accounts, "list_reconciliation_accounts", AsyncMock(return_value=listed))
    specifications = spied(monkeypatch, manual_reconciliation, "load_specification_amounts")
    for module, name in (
      (manual_reconciliation, "load_balance_sheet_snapshot"),
      (attachments_store, "list_attachment_rows_in_range"),
      (signoff_store, "get_latest_signoffs"),
    ):
      monkeypatch.setattr(module, name, AsyncMock(side_effect=RuntimeError(f"{name} down")))

    async def broken(session: Any, *_args: Any) -> None:
      await session.execute(text("SELECT boom"))

    monkeypatch.setattr(bokslutsbilagor, "_signoffs_on", broken)
    report = await generate_bokslutsbilagor(year.session, year.company_id, str(year.period_id), user_id=year.user_id)
    assert report is not None and len(report["accounts"]) == 3
    assert [(a["closing_balance"], a["signoff"], a["attachments"]) for a in report["accounts"]] == [(None, None, [])] * 3
    specifications.assert_not_awaited()
