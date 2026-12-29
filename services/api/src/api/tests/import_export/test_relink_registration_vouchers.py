"""Port of src/extensions/general/arcim-migration/lib/__tests__/relink-registration-vouchers.test.ts. The invoices are real
rows; the provider's registers and the linker are stand-ins."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices.link_migrated_registration_vouchers import link_migrated_registration_vouchers
from api.migration_providers import provider_client, provider_data_fetcher
from api.migration_providers import relink_registration_vouchers as relink_module
from api.migration_providers.migration_run import keep_finished_writes
from api.migration_providers.provider_data_fetcher import HydratedInvoices
from api.migration_providers.relink_registration_vouchers import relink_registration_vouchers
from api.models.user import User
from api.tests.banking.match_fakes import insert_invoice, insert_supplier_invoice
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_lines, insert_posted_journal_entry, post
from api.tests.import_export.arcim import Fakes
from api.tests.invoicing.conftest import refuse
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

HYDRATION = {"needed": 0, "hydrated": 0, "failed": 0, "skippedForBudget": 0}
COUNTED = ("scanned", "linked", "noRef", "refNotFetched", "unresolved", "ambiguous", "amountMismatch", "alreadyLinked")
EMPTY_COUNTS: dict[str, Any] = {**dict.fromkeys(COUNTED, 0), "reports": []}


def listed(number: str, issued: str = "2025-03-14", ref: tuple[str, int] | None = None, dto_id: str | None = None) -> dict[str, Any]:
  """A provider's invoice; a Fortnox supplier invoice as it was read before crm#1157 has its löpnummer as id and number."""
  voucher = {"sourceVoucher": {"series": ref[0], "number": ref[1]}} if ref else {}
  return {"id": dto_id or number, "invoiceNumber": number, "issueDate": issued, **voucher}


class Books:
  """The company's invoices, beside the two registers the provider answers."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
    self.session, self.company, self.user, self.fakes = session, company, user, fakes

  def provider(self, *, sales: list[dict[str, Any]] | None = None, supplier: list[dict[str, Any]] | None = None, unhydrated: tuple[str, ...] = ()) -> None:
    self.fakes.fetch_sales_invoices_hydrated.answer = HydratedInvoices(sales or [], frozenset(unhydrated), HYDRATION)
    self.fakes.fetch_supplier_invoices_hydrated.answer = HydratedInvoices(supplier or [], frozenset(), HYDRATION)

  async def sale(self, number: str, issued: str, *, company: UUID | None = None, **values: Any) -> str:
    row = {"invoice_number": number, "invoice_date": date.fromisoformat(issued), "total_sek": 1000, **values}
    return str(await insert_invoice(self.session, company or self.company, self.user.id, **row))

  async def purchase(self, number: str | None, issued: str, total_sek: float = 1250, **values: Any) -> str:
    row = {"supplier_invoice_number": number, "invoice_date": date.fromisoformat(issued), "total_sek": total_sek, **values}
    return str(await insert_supplier_invoice(self.session, self.company, self.user.id, **row))

  async def relink(self, **options: Any) -> dict[str, Any]:
    return await relink_registration_vouchers(self.session, company_id=str(self.company), consent_id="consent-1", **options)

  @property
  def handed_over(self) -> list[dict[str, Any]]:
    return self.fakes.link_migrated_registration_vouchers.calls[-1][1]["invoices"]


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Books:
  fakes = Fakes(monkeypatch)
  fakes.patch(provider_client, "resolve_consent", {"consent": {"provider": "fortnox"}, "accessToken": "tok"})
  fakes.patch(provider_data_fetcher, "fetch_sales_invoices_hydrated")
  fakes.patch(provider_data_fetcher, "fetch_supplier_invoices_hydrated")
  fakes.patch(relink_module, "link_migrated_registration_vouchers", lambda *, invoices, **_: {**EMPTY_COUNTS, "scanned": len(invoices)})
  return Books(session, company, user, fakes)


async def test_joins_the_registers_to_the_unlinked_invoices(books: Books) -> None:
  books.provider(sales=[listed("1001", ref=("A", 329)), listed("9999")], supplier=[listed("L-77", "2025-05-02", ("B", 5))])
  sale = await books.sale("1001", "2025-03-14")
  purchase = await books.purchase("L-77", "2025-05-02", 2500, currency="EUR")

  result = await books.relink()

  assert books.fakes.resolve_consent.args == [(str(books.company), "consent-1")]
  assert books.fakes.fetch_sales_invoices_hydrated.args == books.fakes.fetch_supplier_invoices_hydrated.args == [("fortnox", "tok", None)]
  [(_, given)] = books.fakes.link_migrated_registration_vouchers.calls
  assert (given["company_id"], given["dry_run"]) == (str(books.company), False)
  common = {"refNotFetched": False}
  assert given["invoices"] == [
    common
    | {
      "invoiceId": sale,
      "kind": "customer",
      "sourceVoucher": {"series": "A", "number": 329},
      "invoiceDate": "2025-03-14",
      "totalSek": 1000,
      "currencyCode": "SEK",
      "invoiceNumber": "1001",
    },
    common
    | {
      "invoiceId": purchase,
      "kind": "supplier",
      "sourceVoucher": {"series": "B", "number": 5},
      "invoiceDate": "2025-05-02",
      "totalSek": 2500,
      "currencyCode": "EUR",
      "invoiceNumber": "L-77",
    },
  ]
  assert {key: result[key] for key in ("providerInvoices", "matched", "unmatched", "scanned")} == {
    "providerInvoices": 3,
    "matched": 2,
    "unmatched": 1,
    "scanned": 2,
  }
  assert result["hydration"] == {"sales": HYDRATION, "supplier": HYDRATION}


async def test_a_supplier_credit_note_debits_the_payable(books: Books) -> None:
  books.provider(supplier=[listed("K-1", "2025-05-02", ("B", 6)), listed("K-0", "2025-04-02", ("B", 2))])
  note = await books.purchase("K-1", "2025-05-02", is_credit_note=True, status="credited", remaining_amount=0)
  # As stored before #2838: a negative total on a row without the flag.
  earlier = await books.purchase("K-0", "2025-04-02", -800, total=-800)
  await books.relink()
  assert [(given["invoiceId"], given["totalSek"]) for given in books.handed_over] == [(note, -1250), (earlier, -800)]


async def test_an_invoice_never_read_in_detail_is_unknown_not_without_a_voucher(books: Books) -> None:
  books.provider(sales=[listed("1001"), listed("1002")], unhydrated=("1002",))
  read, unread = await books.sale("1001", "2025-03-14"), await books.sale("1002", "2025-03-14")
  await books.relink()
  assert [(given["invoiceId"], given["sourceVoucher"], given["refNotFetched"]) for given in books.handed_over] == [(read, None, False), (unread, None, True)]


async def test_an_invoice_made_here_with_a_providers_number_is_not_handed_over(books: Books) -> None:
  books.provider(sales=[listed("1001", ref=("A", 329)), listed("1002", "2025-03-15T00:00:00", ("A", 330))])
  await books.sale("1001", "2025-09-01")
  migrated = await books.sale("1002", "2025-03-15")
  result = await books.relink()
  assert [given["invoiceId"] for given in books.handed_over] == [migrated]
  assert (result["providerInvoices"], result["matched"], result["unmatched"]) == (2, 1, 1)


async def test_a_number_and_date_shared_by_two_on_either_side_joins_nothing(books: Books) -> None:
  shared = [listed("1001", "2025-05-02", ("B", 5)), listed("1001", "2025-05-02", ("B", 6))]
  books.provider(supplier=[*shared, listed("2002", "2025-06-01", ("B", 7))])
  await books.purchase("1001", "2025-05-02")
  await books.purchase("2002", "2025-06-01")
  await books.purchase("2002", "2025-06-01")
  result = await books.relink()
  assert books.handed_over == []
  assert (result["providerInvoices"], result["matched"], result["unmatched"]) == (3, 0, 3)


async def test_a_fortnox_supplier_invoice_joins_on_its_lopnummer(books: Books) -> None:
  books.provider(supplier=[listed(f"2187992{n}", f"2026-09-2{n - 1}", ("D", 361 + n), str(361 + n)) for n in (6, 7, 8)])
  kept = await books.purchase("21879926", "2026-09-25", fortnox_number="367")
  # Imported before fortnox_number: the löpnummer is its supplier number.
  earlier = await books.purchase("368", "2026-09-26")
  # Another Fortnox invoice under the supplier number 369 has.
  await books.purchase("21879928", "2026-09-27", fortnox_number="12")
  result = await books.relink()
  assert [given["invoiceId"] for given in books.handed_over] == [kept, earlier]
  assert (result["matched"], result["unmatched"]) == (2, 1)


async def test_reads_only_this_companys_issued_and_unlinked_invoices(books: Books) -> None:
  period = await insert_fiscal_period(books.session, books.user.id, books.company)
  posted_entry = await insert_posted_journal_entry(books.session, Seeded(books.user.id, books.company, period), voucher_number=1)
  numbers = ["1", "2", "3"]
  books.provider(sales=[listed(number) for number in numbers], supplier=[listed("7")])
  await books.sale("1", "2025-03-14", status="draft")
  await books.sale("2", "2025-03-14", journal_entry_id=posted_entry)
  await books.sale("3", "2025-03-14", company=await make_company(books.session, books.user, active=False))
  await books.purchase("7", "2025-03-14", registration_journal_entry_id=posted_entry)
  await books.relink(dry_run=True)
  [(_, given)] = books.fakes.link_migrated_registration_vouchers.calls
  assert (given["invoices"], given["dry_run"]) == ([], True)


async def test_a_link_that_fails_keeps_the_ones_before_it(books: Books, worker_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(relink_module, "link_migrated_registration_vouchers", link_migrated_registration_vouchers)
  seeded = Seeded(books.user.id, books.company, await insert_fiscal_period(books.session, books.user.id, books.company))
  vouchers: list[UUID] = []
  for number, lines in ((1, [Line("1510", 1000), Line("3001", 0, 1000)]), (2, [Line("5010", 1250), Line("2440", 0, 1250)])):
    entry = await insert_draft_journal_entry(books.session, seeded, voucher_number=number)
    await books.session.execute(
      text("UPDATE journal_entries SET source_voucher_series = 'A', source_voucher_number = :n WHERE id = :id"), {"n": number, "id": entry}
    )
    await insert_lines(books.session, entry, lines)
    await post(books.session, entry)
    vouchers.append(entry)
  books.provider(sales=[listed("1001", "2026-06-01", ("A", 1))], supplier=[listed("L-77", "2026-06-01", ("A", 2))])
  await books.sale("1001", "2026-06-01")
  await books.purchase("L-77", "2026-06-01")
  linked = text("""SELECT (SELECT journal_entry_id FROM invoices WHERE company_id = :c),
    (SELECT registration_journal_entry_id FROM supplier_invoices WHERE company_id = :c)""")

  async with refuse(books.session, "supplier_invoices", "UPDATE"):
    with pytest.raises(RuntimeError, match="Failed to link supplier invoice .*connection reset"):
      await relink_registration_vouchers(worker_session, company_id=str(books.company), consent_id="consent-1")
    await keep_finished_writes(worker_session)
  assert tuple((await books.session.execute(linked, {"c": books.company})).one()) == (vouchers[0], None)

  result = await relink_registration_vouchers(worker_session, company_id=str(books.company), consent_id="consent-1")
  await worker_session.rollback()
  assert result["linked"] == 1
  assert tuple((await books.session.execute(linked, {"c": books.company})).one()) == tuple(vouchers)
