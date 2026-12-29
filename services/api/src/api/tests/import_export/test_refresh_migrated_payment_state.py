"""Ports of src/extensions/general/arcim-migration/lib/__tests__/refresh-migrated-payment-state.test.ts and
__tests__/supplier-invoice-identity.test.ts: the repair pass asks the provider rather than guessing, writes only the four
payment columns, and never touches a row already booked or paid here. The rows are real; the provider is a stand-in."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.migration_providers import provider_client, provider_data_fetcher
from api.migration_providers import refresh_migrated_payment_state as refresh_module
from api.migration_providers.complete_bokio_supplier_invoices import BokioSupplierSnapshot
from api.migration_providers.refresh_migrated_payment_state import refresh_migrated_supplier_payment_state
from api.migration_providers.supplier_invoice_identity import join_key, listed_match_number, stored_match_number, unique_by_key
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier, insert_supplier_invoice
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.import_export.arcim import Fakes
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TestSupplierInvoiceIdentity:
  def test_matches_fortnox_on_the_lopnummer_and_any_other_on_the_supplier_number(self) -> None:
    assert listed_match_number("fortnox", {"id": "367", "invoiceNumber": "21879926"}) == "367"
    assert listed_match_number("visma", {"id": "guid-1", "invoiceNumber": "21879926"}) == "21879926"
    assert stored_match_number("fortnox", {"supplier_invoice_number": "21879926", "fortnox_number": "367"}) == "367"
    assert stored_match_number("fortnox", {"supplier_invoice_number": "367", "fortnox_number": None}) == "367"
    assert stored_match_number("visma", {"supplier_invoice_number": "21879926", "fortnox_number": "367"}) == "21879926"

  def test_falls_back_to_the_supplier_number_without_a_lopnummer(self) -> None:
    assert listed_match_number("fortnox", {"id": " ", "invoiceNumber": "21879926"}) == "21879926"

  def test_joins_on_a_number_and_a_calendar_day_only(self) -> None:
    assert join_key("1", "2026-01-02T00:00:00") == "1::2026-01-02"
    assert [join_key(*key) for key in ((None, "2026-01-02"), ("", "2026-01-02"), ("1", None), ("1", "2 jan 2026"))] == [None] * 4

  def test_forgets_a_key_seen_more_than_once(self) -> None:
    assert unique_by_key(["a1", "b1", "a2", "a3", ""], lambda row: row[:1]) == {"b": "b1"}


def provider_invoice(number: str, issued: str, total: float, remaining: float, paid_on: str | None = None, **over: Any) -> dict[str, Any]:
  """A Bokio-shaped supplier invoice DTO: the payment state is derived from the balance, no enum."""
  return {
    "id": f"p-{number}",
    "invoiceNumber": number,
    "issueDate": issued,
    "currencyCode": "SEK",
    "legalMonetaryTotal": {"payableAmount": {"value": total, "currencyCode": "SEK"}},
    "paymentStatus": {
      "paid": total > 0 and remaining <= 0,
      "balance": {"value": remaining, "currencyCode": "SEK"},
      "source": "balance",
      **({"lastPaymentDate": paid_on} if paid_on else {}),
    },
    **over,
  }


class Register:
  """The company's supplier invoices, beside what the provider answers."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, supplier: UUID, fakes: Fakes) -> None:
    self.session, self.company, self.user, self.supplier, self.fakes = session, company, user, supplier, fakes

  def provider(self, *invoices: dict[str, Any], name: str = "bokio") -> None:
    self.fakes.resolve_consent.answer = {"consent": {"provider": name}, "accessToken": "tok", "providerCompanyId": f"{name}-company-1"}
    self.fakes.fetch_supplier_invoices_direct.answer = list(invoices)

  async def invoice(self, number: str | None, issued: str, total: float = 1250, **values: Any) -> str:
    row = {"supplier_id": self.supplier, "supplier_invoice_number": number, "invoice_date": date.fromisoformat(issued), "total": total, **values}
    return str(await insert_supplier_invoice(self.session, row.pop("company", self.company), self.user.id, **row))

  async def refresh(self, **options: Any) -> dict[str, Any]:
    return await refresh_migrated_supplier_payment_state(self.session, company_id=str(self.company), consent_id="consent-1", **options)

  async def read(self, invoice: str) -> tuple[Any, ...]:
    found = await self.session.execute(text("SELECT status, paid_amount, remaining_amount, paid_at FROM supplier_invoices WHERE id = :id"), {"id": invoice})
    return tuple(found.one())


OPEN = ("registered", 0, 1250, None)
PAID = ("paid", 1250, 0, None)


@pytest_asyncio.fixture
async def register(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Register:
  fakes = Fakes(monkeypatch)
  fakes.patch(provider_client, "resolve_consent")
  fakes.patch(provider_data_fetcher, "fetch_supplier_invoices_direct")
  return Register(session, company, user, await insert_supplier(session, company, user.id), fakes)


@pytest.mark.asyncio
class TestRefresh:
  async def test_settles_an_invoice_the_provider_reports_as_paid(self, register: Register) -> None:
    register.provider(provider_invoice("L-100", "2020-08-03", 1250, 0))
    invoice = await register.invoice("L-100", "2020-08-03")
    other = await register.invoice("L-101", "2020-08-03")
    assert await register.refresh() == {"providerInvoices": 1, "matched": 1, "updated": 1, "unchanged": 0, "unmatched": 0, "dryRun": False}
    # Bokio's list names no payment date, so none is written.
    assert await register.read(invoice) == PAID
    assert await register.read(other) == OPEN
    assert register.fakes.resolve_consent.args == [(str(register.company), "consent-1")]
    assert register.fakes.fetch_supplier_invoices_direct.args == [("bokio", "tok", "bokio-company-1")]

  async def test_writes_the_payment_date_the_provider_names(self, register: Register) -> None:
    register.provider(provider_invoice("L-100", "2020-08-03", 1250, 0, "2020-09-15"))
    invoice = await register.invoice("L-100", "2020-08-03")
    await register.refresh()
    assert (await register.read(invoice))[3] == datetime(2020, 9, 15, tzinfo=UTC)

  async def test_writes_a_part_payment(self, register: Register) -> None:
    register.provider(provider_invoice("L-101", "2021-01-05", 1000, 400))
    invoice = await register.invoice("L-101", "2021-01-05", 1000)
    assert (await register.refresh())["updated"] == 1
    assert await register.read(invoice) == ("partially_paid", 600, 400, None)

  @pytest.mark.parametrize("over", [{}, {"status": "draft"}])
  async def test_leaves_an_invoice_still_open_or_never_issued(self, register: Register, over: dict[str, Any]) -> None:
    register.provider(provider_invoice("L-102", "2021-02-05", 1250, 1250, **over))
    invoice = await register.invoice("L-102", "2021-02-05")
    result = await register.refresh()
    assert (result["matched"], result["updated"], result["unchanged"]) == (1, 0, 1)
    assert await register.read(invoice) == OPEN

  async def test_a_status_of_paid_settles_whatever_the_amounts_say(self, register: Register) -> None:
    register.provider(provider_invoice("A1", "2026-01-10", 1250, 1250, status="paid"))
    invoice = await register.invoice("A1", "2026-01-10")
    assert (await register.refresh())["updated"] == 1
    assert await register.read(invoice) == PAID

  async def test_reads_only_open_payables_nothing_here_has_touched(self, register: Register, session: AsyncSession, user: User) -> None:
    period = await insert_fiscal_period(session, user.id, register.company)
    entry = await insert_posted_journal_entry(session, Seeded(user.id, register.company, period), voucher_number=1)
    other = await make_company(session, user, name="Other AB", active=False)
    other_supplier = await insert_supplier(session, other, user.id)
    untouchable: list[dict[str, Any]] = [
      {"registration_journal_entry_id": entry},
      {"payment_journal_entry_id": entry},
      {"paid_amount": 1, "remaining_amount": 1249},
      {"is_credit_note": True, "status": "credited", "remaining_amount": 0},
      *({"status": status} for status in ("paid", "partially_paid", "credited", "reversed")),
      {"company": other, "supplier_id": other_supplier},
    ]
    rows = [await register.invoice(f"L-{i}", "2026-01-10", **values) for i, values in enumerate(untouchable)]
    before = [await register.read(row) for row in rows]
    register.provider(*(provider_invoice(f"L-{i}", "2026-01-10", 1250, 0) for i in range(len(rows))))
    result = await register.refresh()
    assert (result["matched"], result["unmatched"]) == (0, len(rows))
    assert [await register.read(row) for row in rows] == before

  @pytest.mark.parametrize("status", ["approved", "overdue"])
  async def test_refreshes_the_other_open_statuses(self, register: Register, status: str) -> None:
    register.provider(provider_invoice("L-1", "2026-01-10", 1250, 0))
    invoice = await register.invoice("L-1", "2026-01-10", status=status)
    await register.refresh()
    assert await register.read(invoice) == PAID

  async def test_skips_a_number_that_is_not_unique_on_either_side(self, register: Register, session: AsyncSession, user: User) -> None:
    register.provider(
      provider_invoice("L-200", "2021-03-01", 1250, 0), provider_invoice("L-200", "2021-03-01", 900, 0), provider_invoice("L-201", "2021-03-01", 1250, 0)
    )
    second = await insert_supplier(session, register.company, user.id, name="Annan AB")
    rows = [await register.invoice("L-200", "2021-03-01"), *[await register.invoice("L-201", "2021-03-01", supplier_id=s) for s in (register.supplier, second)]]
    result = await register.refresh()
    assert (result["providerInvoices"], result["matched"], result["updated"], result["unmatched"]) == (3, 0, 0, 3)
    assert [await register.read(row) for row in rows] == [OPEN] * 3

  async def test_joins_on_the_date_as_well(self, register: Register) -> None:
    register.provider(provider_invoice("1001", "2021-04-01", 1250, 0))
    invoice = await register.invoice("1001", "2023-09-09")
    result = await register.refresh()
    assert (result["matched"], result["unmatched"]) == (0, 1)
    assert await register.read(invoice) == OPEN

  @pytest.mark.parametrize("over", [{}, {"status": "paid"}])
  async def test_does_not_settle_a_row_without_an_amount(self, register: Register, over: dict[str, Any]) -> None:
    register.provider(provider_invoice("L-300", "2019-06-01", 0, 0, **over))
    invoice = await register.invoice("L-300", "2019-06-01", 0)
    result = await register.refresh()
    assert (result["matched"], result["updated"], result["unchanged"]) == (1, 0, 1)
    assert (await register.read(invoice))[0] == "registered"

  async def test_a_dry_run_reports_what_it_would_write(self, register: Register) -> None:
    register.provider(provider_invoice("L-400", "2020-08-03", 1250, 0))
    invoice = await register.invoice("L-400", "2020-08-03")
    result = await register.refresh(dry_run=True)
    assert (result["matched"], result["updated"], result["dryRun"]) == (1, 1, True)
    assert await register.read(invoice) == OPEN

  async def test_leaves_out_what_a_reconciliation_already_planned_or_a_caller_did_not_match(self, register: Register) -> None:
    register.provider(provider_invoice("L-400", "2020-08-03", 1250, 0))
    invoice = await register.invoice("L-400", "2020-08-03")
    assert (await register.refresh(dry_run=True, exclude_invoice_ids=[invoice]))["updated"] == 0
    assert (await register.refresh(dry_run=True, eligible_invoice_ids=set()))["updated"] == 0
    assert (await register.refresh(dry_run=True, eligible_invoice_ids={invoice}))["updated"] == 1

  @pytest.mark.parametrize(
    "change",
    [
      "status = 'paid'",
      "paid_amount = 1",
      "total = 1300",
      "invoice_date = '2020-08-04'",
      "supplier_invoice_number = 'L-401'",
      "supplier_invoice_number = NULL",
      "is_credit_note = true, status = 'credited', remaining_amount = 0",
      "fortnox_number = '9'",
    ],
  )
  async def test_never_writes_an_invoice_changed_after_it_was_read(self, register: Register, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    register.provider(provider_invoice("L-400", "2020-08-03", 1250, 0, id="8"), name="fortnox")
    invoice = await register.invoice("L-400", "2020-08-03", fortnox_number="8")
    settle: Callable[..., Any] = refresh_module._settle

    async def meanwhile(session: AsyncSession, *args: Any) -> Any:
      await session.execute(text(f"UPDATE supplier_invoices SET {change} WHERE id = :id"), {"id": invoice})
      return await settle(session, *args)

    monkeypatch.setattr(refresh_module, "_settle", meanwhile)
    result = await register.refresh()
    assert (result["matched"], result["updated"], result["unchanged"]) == (1, 0, 1)
    assert (await register.read(invoice))[1] != 1250

  async def test_matches_fortnox_on_the_lopnummer(self, register: Register) -> None:
    """crm#1157: never by the supplier's number, and a row from before fortnox_number holds the löpnummer as its number."""
    register.provider(
      provider_invoice("21879926", "2026-09-25", 608, 0, id="367"),
      provider_invoice("21879927", "2026-09-26", 214, 0, id="368"),
      provider_invoice("", "2026-09-27", 99, 0, id="370"),
      provider_invoice("21879928", "2026-09-28", 50, 0, id="371"),
      name="fortnox",
    )
    kept = await register.invoice("21879926", "2026-09-25", 608, fortnox_number="367")
    earlier = await register.invoice("368", "2026-09-26", 214)
    no_number = await register.invoice(None, "2026-09-27", 99, fortnox_number="370")
    # Another Fortnox invoice with 371's supplier number on the same date.
    other = await register.invoice("21879928", "2026-09-28", 50, fortnox_number="12")
    result = await register.refresh()
    assert (result["providerInvoices"], result["matched"], result["updated"]) == (4, 3, 3)
    assert [(await register.read(row))[0] for row in (kept, earlier, no_number, other)] == ["paid", "paid", "paid", "registered"]

  async def test_a_failed_write_raises_and_keeps_the_ones_already_written(
    self, register: Register, session: AsyncSession, worker_session: AsyncSession
  ) -> None:
    """Reconciliation then leaves the registration unlinked, so the failed rows stay candidates."""
    register.provider(provider_invoice("L-400", "2020-08-03", 1250, 0), provider_invoice("L-401", "2020-08-03", 1250, 0))
    first, second = await register.invoice("L-400", "2020-08-03"), await register.invoice("L-401", "2020-08-03")
    await session.execute(
      text(
        f"""CREATE FUNCTION pg_temp.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
              IF NEW.id = '{second}' THEN RAISE EXCEPTION 'write failed'; END IF; RETURN NEW; END $$"""
      )
    )
    await session.execute(text("CREATE TRIGGER refuse BEFORE UPDATE ON supplier_invoices FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse()"))
    with pytest.raises(RuntimeError, match="write failed"):
      await refresh_migrated_supplier_payment_state(worker_session, company_id=str(register.company), consent_id="consent-1")
    await worker_session.rollback()
    assert await register.read(first) == PAID
    assert await register.read(second) == OPEN

  async def test_reads_a_snapshot_instead_of_asking_again(self, register: Register) -> None:
    invoice = await register.invoice("L-100", "2020-08-03")
    snapshot = BokioSupplierSnapshot({"consent": {"provider": "bokio"}, "accessToken": "tok"}, [provider_invoice("L-100", "2020-08-03", 1250, 0)])
    assert (await register.refresh(snapshot=snapshot))["updated"] == 1
    assert register.fakes.order == []
    assert await register.read(invoice) == (PAID[0], Decimal(1250), Decimal(0), None)
