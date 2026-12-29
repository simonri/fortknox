"""Ports of src/lib/providers/__tests__/{hydrate-invoices,hydrate-invoices-select,hydrate-customers,hydrate-suppliers,
bokio-voucher-hydration}.test.ts: the detail forms behind a short list. Only what is missing is asked for, drafts and open
invoices go first, and what the budget or the provider kept back is reported."""

import asyncio
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common.fetch import FetchInit
from api.migration_providers import provider_data_fetcher as fetcher
from api.migration_providers.bokio_mapper import map_bokio_to_sales_invoice, map_bokio_to_supplier_invoice
from api.migration_providers.provider_data_fetcher import HydratedParties
from api.migration_providers.provider_errors import BokioApiError, FortnoxApiError
from api.tests.import_export.provider_site import ProviderSite, provider_site

pytestmark = pytest.mark.asyncio

type Raw = dict[str, Any]


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> ProviderSite:
  return provider_site(monkeypatch)


OPEN = {"DocumentNumber": 4, "InvoiceDate": "2025-11-01", "Currency": "SEK", "Total": 1250, "Balance": 1250}
PAID = {"DocumentNumber": 5, "InvoiceDate": "2025-11-02", "Currency": "SEK", "Total": 500, "Balance": 0, "FullyPaid": True}


def fortnox_list(items: list[Raw], key: str = "Invoices") -> Raw:
  return {key: items, "MetaInformation": {"@TotalPages": 1, "@CurrentPage": 1, "@TotalResources": len(items)}}


def detail_for(number: int, total: int) -> Raw:
  return {
    "Invoice": {
      "DocumentNumber": number,
      "InvoiceDate": "2025-11-01",
      "Currency": "SEK",
      "Total": total,
      "Balance": total,
      "Net": total * 0.8,
      "TotalVAT": total * 0.2,
      "InvoiceRows": [{"RowId": 1, "Total": total * 0.8, "VAT": 25}],
    }
  }


def fortnox(listed: list[Raw], details: dict[str, Any] | Callable[[str], Any], key: str = "Invoices") -> Callable[[httpx.URL], Any]:
  """Fortnox's list, and its detail forms by number."""

  def serve(url: httpx.URL) -> Any:
    number = detail_number(url)
    if number is None:
      return fortnox_list(listed, key)
    return details(number) if callable(details) else details[number]

  return serve


def detail_number(url: httpx.URL) -> str | None:
  found = re.search(r"/(?:invoices|supplierinvoices|customers|suppliers)/(\d+)$", url.path)
  return found and found.group(1)


def details_asked(site: ProviderSite) -> list[str]:
  return [number for url in site.requests if (number := detail_number(url))]


def ids(records: list[Raw]) -> list[str]:
  return [record["id"] for record in records]


def counts(needed: int, hydrated: int = 0, failed: int = 0, skipped: int = 0, **over: Any) -> Raw:
  return {"needed": needed, "hydrated": hydrated, "failed": failed, "skippedForBudget": skipped, **over}


class TestSalesInvoices:
  async def test_fills_in_the_vat_the_list_payload_omitted(self, site: ProviderSite) -> None:
    site.handler = fortnox([OPEN], {"4": detail_for(4, 1250)})
    result = await fetcher.fetch_sales_invoices_hydrated("fortnox", "token")
    assert (result.hydration, result.unhydrated_ids) == (counts(1, 1), frozenset())
    [invoice] = result.invoices
    assert invoice["taxTotal"]["taxAmount"]["value"] == 250
    assert invoice["legalMonetaryTotal"]["lineExtensionAmount"]["value"] == 1000
    assert len(invoice["lines"]) == 1

  async def test_does_not_spend_a_request_on_an_invoice_that_is_already_complete(self, site: ProviderSite) -> None:
    site.handler = fortnox([OPEN | {"Net": 1000, "TotalVAT": 250, "InvoiceRows": [{"RowId": 1, "Total": 1000, "VAT": 25}]}], {})
    assert (await fetcher.fetch_sales_invoices_hydrated("fortnox", "token")).hydration == counts(0)
    assert details_asked(site) == []

  async def test_requests_the_open_invoice_before_the_paid_one(self, site: ProviderSite) -> None:
    site.handler = fortnox([PAID, OPEN], {"5": detail_for(5, 500), "4": detail_for(4, 1250)})
    await fetcher.fetch_sales_invoices_hydrated("fortnox", "token")
    assert details_asked(site)[0] == "4"

  async def test_requests_a_draft_before_the_open_and_the_paid_invoice(self, site: ProviderSite) -> None:
    """Three requests run at once, so the order is asserted per wave."""
    draft = {"DocumentNumber": 9, "InvoiceDate": "2025-11-03", "Currency": "SEK", "Total": 750, "Balance": 750, "Sent": False, "Booked": False}
    register = [PAID, *(OPEN | {"DocumentNumber": n, "Sent": True} for n in (4, 6, 7)), draft]
    site.handler = fortnox(register, lambda number: detail_for(int(number), 500 if number == "5" else 1250))
    result = await fetcher.fetch_sales_invoices_hydrated("fortnox", "token")
    asked = details_asked(site)
    assert len(asked) == 5
    assert "9" in asked[:3]
    assert asked[-1] == "5"
    assert ids(result.invoices) == ["5", "4", "6", "7", "9"], "the register's own order"

  async def test_reports_what_the_budget_could_not_reach(self, site: ProviderSite) -> None:
    site.handler = fortnox([OPEN, PAID], {})
    result = await fetcher.fetch_sales_invoices_hydrated("fortnox", "token", None, 0)
    assert result.hydration == counts(2, skipped=2, abortedBy="budget")
    assert (len(result.invoices), result.unhydrated_ids) == (2, {"4", "5"})
    assert details_asked(site) == []

  @pytest.mark.parametrize(
    "refusal",
    [
      pytest.param((401, "unauthorized"), id="a dead token"),
      pytest.param(
        (400, {"ErrorInformation": {"error": 1, "message": "Saknar behörighet för kundregister.", "code": 2001538}}), id="the 400 form of a refused resource"
      ),
    ],
  )
  async def test_stops_the_whole_pass_when_the_provider_refuses(self, site: ProviderSite, refusal: Any) -> None:
    """Only the requests already in flight are spent, not all twenty."""
    site.handler = fortnox([OPEN | {"DocumentNumber": 100 + n} for n in range(20)], lambda _number: refusal)
    result = await fetcher.fetch_sales_invoices_hydrated("fortnox", "token")
    assert (result.hydration["abortedBy"], result.hydration["hydrated"], len(result.invoices)) == ("auth", 0, 20)
    assert isinstance(result.auth_error, FortnoxApiError)
    assert 0 < len(details_asked(site)) <= 3
    assert result.hydration["failed"] + result.hydration["skippedForBudget"] == 20

  async def test_does_not_stop_the_pass_on_a_404_for_one_invoice(self, site: ProviderSite) -> None:
    site.handler = fortnox([OPEN, PAID], {"4": (404, "gone"), "5": detail_for(5, 500)})
    assert (await fetcher.fetch_sales_invoices_hydrated("fortnox", "token")).hydration == counts(2, 1, 1)

  async def test_keeps_the_list_form_when_the_detail_fetch_fails(self, site: ProviderSite) -> None:
    site.handler = fortnox([OPEN], {"4": (404, "boom")})
    result = await fetcher.fetch_sales_invoices_hydrated("fortnox", "token")
    assert (result.hydration, result.unhydrated_ids) == (counts(1, failed=1), {"4"})
    [invoice] = result.invoices
    assert invoice["legalMonetaryTotal"]["payableAmount"]["value"] == 1250

  async def test_an_answer_without_the_document_is_a_failed_read(self, site: ProviderSite) -> None:
    site.handler = fortnox([OPEN], {"4": {"Something": "else"}})
    result = await fetcher.fetch_sales_invoices_hydrated("fortnox", "token")
    assert (result.hydration, result.unhydrated_ids) == (counts(1, failed=1), {"4"})

  async def test_asks_björn_lundén_by_invoice_number_not_by_the_entity_id_its_dto_carries(self, site: ProviderSite) -> None:
    raw = {"entityId": 99001, "invoiceNumber": 5, "invoiceDate": "2025-11-01", "currency": "SEK", "amountInLocalCurrency": 1250, "paid": False}
    page = {"data": [raw], "totalPages": 1, "pageRequested": 1, "totalRows": 1}
    site.handler = lambda url: page if url.path.endswith("/batch") else raw | {"vatAmount": 250}
    [invoice] = (await fetcher.fetch_sales_invoices_hydrated("bjornlunden", "token", "user-key")).invoices
    assert [path.rsplit("/", 1)[-1] for path in site.paths] == ["batch", "5"]
    assert invoice["taxTotal"]["taxAmount"]["value"] == 250


class TestAChosenSubsetOfAListedRegister:
  async def test_requests_the_detail_form_only_for_the_invoices_it_was_given(self, site: ProviderSite) -> None:
    site.handler = fortnox([OPEN, PAID, PAID | {"DocumentNumber": 6}], {"5": detail_for(5, 500), "6": detail_for(6, 500)})
    subset = [dto for dto in await fetcher.fetch_sales_invoices_direct("fortnox", "token") if dto["id"] != "4"]
    result = await fetcher.hydrate_sales_invoices("fortnox", "token", None, subset)
    assert (result.hydration, result.unhydrated_ids) == (counts(2, 2), frozenset())
    assert [(dto["id"], len(dto["lines"])) for dto in result.invoices] == [("5", 1), ("6", 1)]
    assert sorted(details_asked(site)) == ["5", "6"]

  async def test_reports_the_subset_it_could_not_reach_in_the_callers_ids(self, site: ProviderSite) -> None:
    site.handler = fortnox([OPEN, PAID], {})
    listed = await fetcher.fetch_sales_invoices_direct("fortnox", "token")
    result = await fetcher.hydrate_sales_invoices("fortnox", "token", None, listed, 0)
    assert (result.hydration, result.unhydrated_ids, len(result.invoices)) == (counts(2, skipped=2, abortedBy="budget"), {"4", "5"}, 2)

  async def test_does_the_same_for_supplier_invoices(self, site: ProviderSite) -> None:
    def row(entity: int, number: str) -> Raw:
      base = {"invoiceDate": "2025-11-01", "currency": "SEK", "amountInLocalCurrency": 1250, "supplierName": "Lev AB", "paid": False}
      return {"entityId": entity, "invoiceNumber": number, **base}

    def serve(url: httpx.URL) -> Any:
      if url.path.endswith("/supplierinvoice/batch"):
        return {"data": [row(442, "L-1"), row(443, "L-2")], "totalPages": 1, "pageRequested": 1, "totalRows": 2}
      assert url.path.endswith("/supplierinvoice/byId/443")
      return row(443, "L-2") | {"vatAmount": 250}

    site.handler = serve
    subset = [dto for dto in await fetcher.fetch_supplier_invoices_direct("bjornlunden", "token", "user-key") if dto["invoiceNumber"] == "L-2"]
    result = await fetcher.hydrate_supplier_invoices("bjornlunden", "token", "user-key", subset)
    assert (result.hydration, result.unhydrated_ids) == (counts(1, 1), frozenset())
    [invoice] = result.invoices
    assert invoice["taxTotal"]["taxAmount"]["value"] == 250
    assert len(site.requests) == 2


class TestSelectingBeforeTheDetailPass:
  old_paid = PAID | {"DocumentNumber": 4, "InvoiceDate": "2024-11-01"}
  unpaid = OPEN | {"DocumentNumber": 5, "InvoiceDate": "2026-02-02"}

  async def test_never_requests_the_detail_of_a_declined_sales_invoice_and_names_it(self, site: ProviderSite) -> None:
    site.handler = fortnox([self.old_paid, self.unpaid], lambda number: detail_for(int(number), 500))
    result = await fetcher.fetch_sales_invoices_hydrated("fortnox", "token", select=lambda dto: not dto["paymentStatus"]["paid"])
    assert (ids(result.invoices), ids(result.excluded or [])) == (["5"], ["4"])
    assert result.hydration == counts(1, 1)
    assert details_asked(site) == ["5"]

  async def test_reports_no_exclusions_without_a_predicate(self, site: ProviderSite) -> None:
    site.handler = fortnox([self.old_paid, self.unpaid], lambda number: detail_for(int(number), 500))
    result = await fetcher.fetch_sales_invoices_hydrated("fortnox", "token")
    assert (len(result.invoices), result.excluded) == (2, [])

  async def test_applies_the_predicate_to_supplier_invoices_the_same_way(self, site: ProviderSite) -> None:
    def row(number: int, day: str) -> Raw:
      return {"GivenNumber": number, "InvoiceDate": day, "Currency": "SEK", "Total": 500, "Balance": 500}

    register = [row(6, "2024-11-01"), row(7, "2026-02-02")]
    site.handler = fortnox(register, {"7": {"SupplierInvoice": row(7, "2026-02-02") | {"SupplierInvoiceRows": []}}}, "SupplierInvoices")
    result = await fetcher.fetch_supplier_invoices_hydrated("fortnox", "token", select=lambda dto: dto["issueDate"] >= "2025-01-01")
    assert (ids(result.invoices), ids(result.excluded or [])) == (["7"], ["6"])
    assert details_asked(site) == ["7"]


CUSTOMER = {
  "CustomerNumber": "1001",
  "Name": "Kund AB",
  "OrganisationNumber": "556677-8899",
  "Address1": "Gatan 1",
  "City": "Stockholm",
  "ZipCode": "111 22",
  "Email": "info@example.test",
  "Phone": "08-123 45",
}
CUSTOMER_DETAIL = CUSTOMER | {"VATNumber": "SE556677889901", "EmailInvoice": "faktura@example.test", "Active": True, "Type": "COMPANY"}
SUPPLIER = {
  "SupplierNumber": "7",
  "Name": "Lieferant GmbH",
  "Address1": "Hauptstrasse 1",
  "City": "Berlin",
  "ZipCode": "10115",
  "Email": "info@example.test",
  "Phone": "+49 30 123",
  "Active": True,
}
SUPPLIER_DETAIL = {key: value for key, value in SUPPLIER.items() if key != "Phone"} | {
  "Phone1": "+49 30 123",
  "Country": "Tyskland",
  "CountryCode": "DE",
  "VATNumber": "DE123456789",
  "Comments": "Betalas i EUR",
  "TermsOfPayment": "20",
}


async def register_of(resource: str, budget_ms: float = 90_000) -> HydratedParties:
  """A Fortnox register as the import job reads it: the listed page, then each record's detail form."""
  listed = (await fetcher.fetch_migration_page("fortnox", "token", None, resource, 1))["items"]
  hydrate = fetcher.hydrate_customers if resource == "customers" else fetcher.hydrate_suppliers
  return await hydrate("fortnox", "token", None, listed, budget_ms)


class TestFortnoxCustomersAndSuppliers:
  """Fortnox lists both registers in a short form: every migrated customer got 30 days, and hardly a supplier a country."""

  async def test_reads_a_customers_terms_vat_number_and_invoice_email_from_its_detail_form(self, site: ProviderSite) -> None:
    site.handler = fortnox([CUSTOMER], {"1001": {"Customer": CUSTOMER_DETAIL | {"TermsOfPayment": "10"}}}, "Customers")
    [customer] = (await register_of("customers")).parties
    assert (customer["defaultPaymentTermsDays"], customer["vatNumber"]) == (10, "SE556677889901")
    assert customer["party"]["contact"]["email"] == "faktura@example.test"
    assert details_asked(site) == ["1001"]

  async def test_keeps_a_stated_0_days(self, site: ProviderSite) -> None:
    site.handler = fortnox([CUSTOMER], {"1001": {"Customer": CUSTOMER_DETAIL | {"TermsOfPayment": "0"}}}, "Customers")
    [customer] = (await register_of("customers")).parties
    assert customer["defaultPaymentTermsDays"] == 0

  async def test_reads_the_customers_own_record_even_when_the_list_names_its_terms(self, site: ProviderSite) -> None:
    site.handler = fortnox([CUSTOMER | {"TermsOfPayment": "15"}], {"1001": {"Customer": CUSTOMER_DETAIL | {"TermsOfPayment": "10"}}}, "Customers")
    [customer] = (await register_of("customers")).parties
    assert (customer["defaultPaymentTermsDays"], customer["vatNumber"]) == (10, "SE556677889901")
    assert details_asked(site) == ["1001"]

  async def test_reads_a_suppliers_country_vat_number_phone_note_and_terms_from_its_detail_form(self, site: ProviderSite) -> None:
    site.handler = fortnox([SUPPLIER], {"7": {"Supplier": SUPPLIER_DETAIL}}, "Suppliers")
    [supplier] = (await register_of("suppliers")).parties
    assert supplier["party"]["postalAddress"]["countryCode"] == "DE"
    assert supplier["party"]["contact"]["telephone"] == "+49 30 123"
    assert (supplier["vatNumber"], supplier["note"], supplier["defaultPaymentTermsDays"]) == ("DE123456789", "Betalas i EUR", 20)
    assert details_asked(site) == ["7"]

  async def test_keeps_the_listed_record_when_its_detail_form_cannot_be_read(self, site: ProviderSite) -> None:
    missing = (404, {"ErrorInformation": {"error": 1, "message": "Kan inte hitta kunden", "code": 2000433}})
    site.handler = fortnox([CUSTOMER], lambda _number: missing, "Customers")
    [customer] = (await register_of("customers")).parties
    assert (customer["party"]["name"], customer.get("defaultPaymentTermsDays")) == ("Kund AB", None)
    site.handler = fortnox([SUPPLIER], lambda _number: missing, "Suppliers")
    [supplier] = (await register_of("suppliers")).parties
    assert (supplier["party"]["name"], supplier["party"]["contact"]["telephone"]) == ("Lieferant GmbH", "+49 30 123")
    assert supplier.get("vatNumber") is None

  @pytest.mark.parametrize(("resource", "listed", "record_id"), [("customers", CUSTOMER, "1001"), ("suppliers", SUPPLIER, "7")])
  async def test_reports_a_record_the_budget_did_not_reach_instead_of_dropping_it(self, site: ProviderSite, resource: str, listed: Raw, record_id: str) -> None:
    site.handler = fortnox([listed], {}, resource.capitalize())
    result = await register_of(resource, 0)
    assert (len(result.parties), result.hydration) == (1, counts(1, skipped=1, abortedBy="budget"))
    assert result.unhydrated_ids == {record_id}
    assert details_asked(site) == []

  @pytest.mark.parametrize("hydrate", [fetcher.hydrate_customers, fetcher.hydrate_suppliers])
  async def test_asks_nothing_of_a_provider_whose_list_is_the_whole_record(self, site: ProviderSite, hydrate: Any) -> None:
    listed = {"id": "c-1", "active": True, "party": {"name": "Kund AB", "identifications": []}, "_raw": {"Id": "c-1"}}
    result = await hydrate("visma", "token", None, [listed])
    assert (result.parties, result.hydration, site.requests) == ([listed], counts(0), [])


BASE = "/v1/companies/source-company"
INVOICE: Raw = {
  "id": "invoice-1",
  "invoiceNumber": "1001",
  "status": "published",
  "invoiceDate": "2025-06-01",
  "currency": "SEK",
  "totalAmount": 1250,
  "totalTax": 250,
  "remainingAmount": 1250,
  "journalEntryRef": {"id": "journal-1"},
  "lineItems": [{"description": "Consulting", "quantity": 1, "unitPrice": 1000, "taxRate": 25}],
}
JOURNAL = {"id": "journal-1", "journalEntryNumber": "V342", "date": "2025-06-01"}
JOURNAL_PATH = f"{BASE}/journal-entries/journal-1"


def bokio(journal: Any = JOURNAL) -> Callable[[httpx.URL], Any]:
  def serve(url: httpx.URL) -> Any:
    if url.path == JOURNAL_PATH:
      return journal
    if url.path == f"{BASE}/credit-notes":
      return {"items": [], "totalPages": 1}
    return INVOICE if url.path.endswith("/invoice-1") else {"items": [INVOICE], "currentPage": 1, "totalPages": 1, "totalItems": 1}

  return serve


async def hydrate_sales(*invoices: Raw, budget_ms: float = 90_000) -> fetcher.HydratedInvoices:
  return await fetcher.hydrate_sales_invoices("bokio", "token", "source-company", invoices, budget_ms)


class TestBokioVouchers:
  """Bokio names an invoice's journal entry by UUID; the SIE linker needs its voucher number."""

  @pytest.mark.parametrize("fetch", [fetcher.fetch_sales_invoices_hydrated, fetcher.fetch_supplier_invoices_hydrated])
  async def test_resolves_the_uuid_to_a_source_voucher_without_refetching_a_complete_invoice(self, site: ProviderSite, fetch: Any) -> None:
    site.handler = bokio()
    result = await fetch("bokio", "token", "source-company")
    [invoice] = result.invoices
    assert (invoice["sourceVoucher"]["series"], invoice["sourceVoucher"]["number"], invoice["_raw"]) == ("V", 342, INVOICE)
    assert result.unhydrated_ids == frozenset()
    assert site.paths.count(JOURNAL_PATH) == 1
    assert not any(path.endswith("/invoice-1") for path in site.paths)

  async def test_reads_an_entry_two_invoices_share_once(self, site: ProviderSite) -> None:
    site.handler = bokio()
    result = await hydrate_sales(*(map_bokio_to_sales_invoice(INVOICE | {"id": name}) for name in ("a", "b")))
    assert [dto["sourceVoucher"] for dto in result.invoices] == [{"series": "V", "number": 342}] * 2
    assert site.paths == [JOURNAL_PATH]

  async def test_uses_the_voucher_without_hydrating_a_supplier_detail_payload(self, site: ProviderSite) -> None:
    site.handler = bokio()
    [listed] = (await fetcher.fetch_migration_page("bokio", "token", "source-company", "supplierInvoices", 1))["items"]
    del listed["taxTotal"]
    result = await fetcher.hydrate_supplier_invoices("bokio", "token", "source-company", [listed])
    assert f"{BASE}/supplier-invoices/invoice-1" not in site.paths
    assert result.invoices[0]["sourceVoucher"] == {"series": "V", "number": 342, "date": "2025-06-01"}

  async def test_keeps_an_explicit_unresolved_marker_after_a_supplier_voucher_failed(self, site: ProviderSite) -> None:
    site.handler = bokio((403, ""))
    unresolved = {key: value for key, value in INVOICE.items() if key != "totalTax"}
    dto = map_bokio_to_supplier_invoice(unresolved | {"lineItems": [{"quantity": 1, "unitPrice": 1000, "taxRate": None}]})
    result = await fetcher.hydrate_supplier_invoices("bokio", "token", "source-company", [dto])
    assert result.unhydrated_ids == {dto["id"]}
    evidence = result.invoices[0]["supplierEvidence"]
    assert (evidence["vatSource"], evidence["itemsComplete"]) == ("unresolved", False)

  async def test_also_resolves_credit_notes_and_keeps_the_invoice_they_name(self, site: ProviderSite) -> None:
    site.handler = bokio()
    credit = map_bokio_to_sales_invoice(INVOICE | {"creditDate": "2025-06-01", "invoiceRef": {"id": "original-1"}})
    [invoice] = (await hydrate_sales(credit)).invoices
    assert (invoice["invoiceTypeCode"], invoice["creditedInvoiceRef"]["id"]) == ("381", "original-1")
    assert invoice["sourceVoucher"] == {"series": "V", "number": 342}

  async def test_requests_no_journal_for_an_invoice_that_names_none(self, site: ProviderSite) -> None:
    result = await hydrate_sales(map_bokio_to_sales_invoice(INVOICE | {"journalEntryRef": None}))
    assert (site.requests, result.invoices[0].get("sourceVoucher"), result.hydration) == ([], None, counts(0))

  async def test_keeps_recovered_lines_when_the_journal_scope_is_unavailable(self, site: ProviderSite) -> None:
    site.handler = bokio((403, ""))
    result = await hydrate_sales(map_bokio_to_sales_invoice(INVOICE | {"lineItems": []}))
    [invoice] = result.invoices
    assert (len(invoice["lines"]), invoice.get("sourceVoucher"), result.unhydrated_ids) == (1, None, {"invoice-1"})

  @pytest.mark.parametrize("status", [401, 403, 404])
  async def test_reports_a_failed_journal_lookup_instead_of_claiming_there_was_no_voucher(self, site: ProviderSite, status: int) -> None:
    """The refusal comes back too: it tells a dead token (401) from one without the journal scope (403)."""
    site.handler = bokio((status, ""))
    listed = map_bokio_to_sales_invoice(INVOICE)
    result = await hydrate_sales(listed)
    assert (result.invoices, result.unhydrated_ids, result.hydration["failed"]) == ([listed], {"invoice-1"}, 1)
    if status == 404:
      assert (result.hydration.get("abortedBy"), result.auth_error) == (None, None)
    else:
      assert isinstance(result.auth_error, BokioApiError)
      assert (result.hydration["abortedBy"], result.auth_error.status_code) == ("auth", status)

  @pytest.mark.parametrize("over", [{"id": "another-journal"}, {"journalEntryNumber": "unreadable"}])
  async def test_does_not_attach_an_uncorroborated_journal(self, site: ProviderSite, over: Raw) -> None:
    site.handler = bokio(JOURNAL | over)
    result = await hydrate_sales(map_bokio_to_sales_invoice(INVOICE))
    assert (result.invoices[0].get("sourceVoucher"), result.unhydrated_ids) == (None, {"invoice-1"})

  async def test_keeps_the_journal_read_inside_the_hydration_deadline(self, site: ProviderSite, monkeypatch: pytest.MonkeyPatch) -> None:
    signals: list[Any] = []

    async def never(_url: str, init: FetchInit | None = None) -> httpx.Response:
      signal = (init or {}).get("signal")
      signals.append(signal)
      aborted = asyncio.Event()
      assert signal is not None
      signal.add_event_listener(aborted.set)
      await aborted.wait()
      raise signal.reason

    monkeypatch.setattr(fetch_module, "fetch", never)
    result = await asyncio.wait_for(hydrate_sales(map_bokio_to_sales_invoice(INVOICE), budget_ms=50), 5)
    assert (result.hydration["abortedBy"], result.unhydrated_ids) == ("budget", {"invoice-1"})
    [signal] = signals
    assert signal.aborted
