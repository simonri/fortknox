"""Ports of src/lib/providers/__tests__/{migration-pages,migration-load-pages,bjornlunden-registers,bokio-credit-notes,
invoice-completion-pages,provider-data-fetcher,underlag-import}.test.ts: the registers read from a provider, page by page and whole."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from api.migration_providers import company_information
from api.migration_providers import provider_data_fetcher as fetcher
from api.migration_providers.bokio_client import BokioPage
from api.migration_providers.bokio_mapper import map_bokio_to_sales_invoice
from api.migration_providers.provider_catalog import supports_underlag_import
from api.migration_providers.provider_errors import BokioApiError
from api.migration_providers.visma_client import VismaApiError
from api.migration_providers.wint_client import WintPage
from api.tests.import_export.arcim import Fake
from api.tests.import_export.provider_site import ProviderSite, provider_site

pytestmark = pytest.mark.asyncio

TIMEOUT = 60_000
needs_visma_mapper = pytest.mark.needs_stub("api.migration_providers.visma_mapper")


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> ProviderSite:
  return provider_site(monkeypatch)


class Clients:
  """Every provider's client replaced by the same three calls."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.page, self.detail, self.paginated = (Fake(name, []) for name in ("get_page", "detail", "get_paginated"))
    client = SimpleNamespace(get_page=self.page, get=self.detail, get_detail=self.detail, get_paginated=self.paginated)
    for name in ("fortnox", "visma", "briox", "bokio", "bjorn_lunden", "wint"):
      monkeypatch.setattr(fetcher, f"_{name}_client", client)


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch) -> Clients:
  return Clients(monkeypatch)


def page_of(items: list[dict[str, Any]], page: int = 1, total_pages: int = 1, total: int = 0) -> BokioPage:
  return BokioPage(items, page, total_pages, total)


def listed(given_number: str, **over: Any) -> dict[str, Any]:
  """A Fortnox supplier invoice in the list form's own spelling."""
  return {
    "GivenNumber": given_number,
    "InvoiceNumber": f"F-{given_number}",
    "InvoiceDate": "2026-09-01",
    "DueDate": "2026-10-01",
    "SupplierNumber": "7",
    "SupplierName": "Leverantören AB",
    "Total": "1250",
    "Balance": "1250",
    "Booked": True,
    "Cancel": False,
    **over,
  }


REGISTER = [
  listed("3611"),
  listed("3612", PaymentPending=True),
  listed("3613", Total="-200", Balance="-200"),
  listed("3614", Balance="0"),
  listed("3615", Booked=False),
  listed("3616", Cancel=True),
]
OPEN_IDS = ["3611", "3612", "3613"]


class TestDurableListing:
  @needs_visma_mapper
  async def test_fetches_only_the_requested_visma_page_at_its_documented_limit(self, clients: Clients) -> None:
    clients.page.answer = page_of([{"Id": "customer-1", "Name": "Example"}], 3, 24, 23001)
    result = await fetcher.fetch_migration_page("visma", "token", None, "customers", 3)
    assert (result["nextPage"], result["total"], [dto["id"] for dto in result["items"]]) == (4, 23001, ["customer-1"])

  async def test_asks_visma_for_the_page_with_1000_rows_and_the_list_timeout(self, clients: Clients) -> None:
    clients.page.answer = page_of([], 3, 3)
    await fetcher.fetch_migration_page("visma", "token", None, "customers", 3)
    assert clients.page.calls == [(("token", "/customers"), {"page": 3, "page_size": 1000, "timeout_ms": TIMEOUT})]

  @pytest.mark.parametrize("provider", ["fortnox", "briox", "bokio", "bjornlunden", "wint"])
  async def test_gives_a_register_page_the_list_timeout_not_the_record_timeout(self, clients: Clients, provider: str) -> None:
    clients.page.answer = WintPage([], 1, 0, 200) if provider == "wint" else page_of([])
    await fetcher.fetch_migration_page(provider, "token", "tenant", "customers", 1)
    [(_, options)] = clients.page.calls
    assert options == {"page": 1, "timeout_ms": TIMEOUT}

  async def test_counts_wints_pages_from_its_totals(self, clients: Clients) -> None:
    clients.page.answer = WintPage([], 3, 401, 200)
    result = await fetcher.fetch_migration_page("wint", "token", None, "customers", 3)
    assert result == {"items": [], "nextPage": None, "total": 401}
    clients.page.answer = WintPage([], 2, 401, 200)
    with pytest.raises(RuntimeError, match="EMPTY_PAGE"):
      await fetcher.fetch_migration_page("wint", "token", None, "customers", 2)

  async def test_lists_nothing_for_a_register_the_provider_lacks(self, clients: Clients) -> None:
    assert await fetcher.fetch_migration_page("wint", "token", None, "suppliers", 1) == {"items": [], "nextPage": None, "total": 0}
    assert clients.page.calls == []

  @pytest.mark.parametrize("provider", ["bokio", "bjornlunden"])
  async def test_refuses_a_page_without_the_company_the_request_names(self, clients: Clients, provider: str) -> None:
    with pytest.raises(RuntimeError, match="MIGRATION_SOURCE_IDENTITY_MISSING"):
      await fetcher.fetch_migration_page(provider, "token", None, "customers", 1)

  async def test_gives_the_bokio_credit_notes_read_on_sales_page_1_the_list_timeout_too(self, clients: Clients) -> None:
    clients.page.answer = page_of([])
    await fetcher.fetch_migration_page("bokio", "token", "tenant", "salesInvoices", 1)
    assert [(args[2], options["timeout_ms"]) for args, options in clients.page.calls] == [("/invoices", TIMEOUT), ("/credit-notes", TIMEOUT)]

  @pytest.mark.parametrize("provider", ["fortnox", "briox", "bjornlunden"])
  async def test_honors_the_final_pages_metadata_without_starting_another(self, clients: Clients, provider: str) -> None:
    clients.page.answer = page_of([], 7, 7, 600)
    assert (await fetcher.fetch_migration_page(provider, "token", "tenant", "customers", 7))["nextPage"] is None
    assert len(clients.page.calls) == 1

  async def test_lists_the_whole_fortnox_supplier_register_never_its_unpaid_filter(self, clients: Clients) -> None:
    clients.page.answer = page_of([])
    await fetcher.fetch_migration_page("fortnox", "token", None, "supplierInvoices", 1)
    await fetcher.fetch_migration_page("fortnox", "token", None, "supplierInvoices", 1, all_supplier_invoices=True)
    await fetcher.fetch_migration_page("fortnox", "token", None, "salesInvoices", 1, all_supplier_invoices=True)
    assert [args[1] for args in clients.page.args] == ["/supplierinvoices", "/supplierinvoices", "/invoices"]

  async def test_keeps_the_open_fortnox_supplier_invoices_and_says_what_it_declined(self, clients: Clients) -> None:
    clients.page.answer = page_of(REGISTER, total=len(REGISTER))
    result = await fetcher.fetch_migration_page("fortnox", "token", None, "supplierInvoices", 1)
    assert [dto["id"] for dto in result["items"]] == OPEN_IDS
    assert result["declined"] == {"paid": 1, "unbooked": 1, "cancelled": 1}
    assert result["total"] == len(REGISTER)

  async def test_keeps_every_fortnox_supplier_invoice_when_the_job_asks_for_all(self, clients: Clients) -> None:
    clients.page.answer = page_of(REGISTER, total=len(REGISTER))
    result = await fetcher.fetch_migration_page("fortnox", "token", None, "supplierInvoices", 1, all_supplier_invoices=True)
    assert len(result["items"]) == len(REGISTER)
    assert "declined" not in result

  async def test_reads_on_past_a_fortnox_page_of_only_settled_supplier_invoices(self, clients: Clients) -> None:
    clients.page.answer = page_of([listed("1", Balance="0"), listed("2", Balance="0.00")], 1, 3, 250)
    result = await fetcher.fetch_migration_page("fortnox", "token", None, "supplierInvoices", 1)
    assert (result["items"], result["nextPage"], result["declined"]) == ([], 2, {"paid": 2})

  async def test_reads_the_open_fortnox_supplier_invoices_outside_a_job_the_same_way_500_per_page(self, clients: Clients) -> None:
    clients.paginated.answer = REGISTER
    invoices = await fetcher.fetch_supplier_invoices_direct("fortnox", "token")
    assert clients.paginated.calls == [(("token", "/supplierinvoices", "SupplierInvoices"), {"page_size": 500})]
    assert [dto["id"] for dto in invoices] == OPEN_IDS

  async def test_does_not_accept_a_repeated_or_unexpectedly_empty_page_as_completion(self, clients: Clients) -> None:
    clients.page.answer = page_of([], 1, 3, 2500)
    with pytest.raises(RuntimeError, match="PAGE_MISMATCH"):
      await fetcher.fetch_migration_page("visma", "token", None, "customers", 2)
    with pytest.raises(RuntimeError, match="EMPTY_PAGE"):
      await fetcher.fetch_migration_page("visma", "token", None, "customers", 1)

  async def test_does_not_swallow_provider_rate_limiting(self, clients: Clients) -> None:
    clients.page.answer = limited = VismaApiError("rate limited", 429)
    with pytest.raises(VismaApiError) as raised:
      await fetcher.fetch_migration_page("visma", "token", None, "customers", 1)
    assert raised.value is limited

  @pytest.mark.parametrize("resource", ["suppliers", "supplierInvoices"])
  async def test_continues_past_an_unavailable_bokio_supplier_endpoint(self, clients: Clients, resource: str) -> None:
    clients.page.answer = BokioApiError("not found", 404)
    assert await fetcher.fetch_migration_page("bokio", "token", "tenant", resource, 1) == {"items": [], "nextPage": None, "total": 0}

  @pytest.mark.parametrize(("resource", "status"), [*(("suppliers", s) for s in (401, 403, 429, 500)), ("customers", 404), ("salesInvoices", 404)])
  async def test_keeps_every_other_bokio_failure(self, clients: Clients, resource: str, status: int) -> None:
    """A refused supplier register, and a missing customer or sales endpoint, are no empty register."""
    clients.page.answer = failure = BokioApiError("provider failed", status)
    with pytest.raises(BokioApiError) as raised:
      await fetcher.fetch_migration_page("bokio", "token", "tenant", resource, 1)
    assert raised.value is failure


def _load_invoice(provider: str, index: int) -> dict[str, Any]:
  day, paid = f"{2024 + index % 3}-02-10", index % 3 == 0
  if provider == "visma":
    return {
      "Id": f"load-{index}",
      "InvoiceNumber": str(index + 1),
      "InvoiceDate": day,
      "DueDate": day,
      "CustomerId": f"customer-{index % 250}",
      "InvoiceCustomerName": f"Synthetic customer {index % 250}",
      "CurrencyCode": "SEK",
      "TotalAmount": 375,
      "TotalVatAmount": 75,
      "RemainingAmount": 0 if paid else 375,
      "IsSent": True,
      "Rows": [{"LineNumber": n, "Text": f"Row {n}", "Quantity": 1, "UnitPrice": 100, "AmountNoVat": 100, "PercentVat": 25} for n in (1, 2, 3)],
    }
  return {
    "id": f"load-{index}",
    "invoiceNumber": str(index + 1),
    "invoiceDate": day,
    "dueDate": day,
    "customerRef": {"id": f"customer-{index % 250}", "name": f"Synthetic customer {index % 250}"},
    "currency": "SEK",
    "totalAmount": 375,
    "totalTax": 75,
    "paidAmount": 375 if paid else 0,
    "status": "paid" if paid else "published",
    "lineItems": [{"id": str(n), "description": f"Row {n}", "quantity": 1, "unitPrice": 100, "taxRate": 25} for n in (1, 2, 3)],
  }


@pytest.mark.parametrize("provider", [pytest.param("visma", marks=needs_visma_mapper), "bokio"])
async def test_reads_all_25_000_invoices_through_the_real_client_and_mapper(site: ProviderSite, provider: str) -> None:
  count = 25_000
  size, host = (1000, "eaccountingapi.vismaonline.com") if provider == "visma" else (50, "api.bokio.se")
  requested: list[int] = []

  def serve(url: httpx.URL) -> Any:
    assert url.host == host
    if url.path.endswith("/credit-notes"):
      return {"items": [], "currentPage": 1, "totalPages": 0, "totalItems": 0}
    page = int(url.params["$page" if provider == "visma" else "page"])
    assert int(url.params["$pagesize" if provider == "visma" else "pageSize"]) == size
    requested.append(page)
    items = [_load_invoice(provider, index) for index in range((page - 1) * size, min(page * size, count))]
    if provider == "visma":
      return {"Data": items, "Meta": {"TotalNumberOfPages": count // size, "TotalNumberOfResults": count}}
    return {"items": items, "currentPage": page, "totalPages": count // size, "totalItems": count}

  site.handler = serve
  ids: list[str] = []
  lines, total, following = 0, 0, 1
  while following is not None:
    page = await fetcher.fetch_migration_page(provider, "synthetic-token", "synthetic-company", "salesInvoices", following)
    assert page["total"] == count
    assert len(page["items"]) <= size
    ids += [dto["id"] for dto in page["items"]]
    lines += sum(len(dto["lines"]) for dto in page["items"])
    total += sum(dto["legalMonetaryTotal"]["payableAmount"]["value"] for dto in page["items"])
    following = page["nextPage"]
  assert requested == list(range(1, count // size + 1))
  assert (len(ids), len(set(ids)), "load-24999" in ids) == (count, count, True)
  assert (lines, total) == (75_000, 9_375_000)


class TestBjornLundenRegisters:
  """/customer and /supplier answer one bare array and ignore paging; read as an envelope they imported nobody."""

  async def test_reads_the_whole_customer_register_from_the_one_bare_array_as_one_page(self, site: ProviderSite) -> None:
    site.handler = lambda _url: [
      {"id": 1001, "name": "Kund Ett AB", "organisationNumber": "5566778899", "closed": False},
      {"id": 1002, "name": "Kund Två AB", "closed": False},
      {"id": 1003, "name": "Nedlagd AB", "closed": True},
    ]
    page = await fetcher.fetch_migration_page("bjornlunden", "token", "user-key", "customers", 1)
    [path] = site.paths
    assert path.endswith("/customer")
    assert page["nextPage"] is None
    assert [(dto["id"], dto["active"]) for dto in page["items"]] == [("1001", True), ("1002", True), ("1003", False)]
    assert page["items"][0]["party"]["identifications"] == [{"id": "5566778899", "schemeId": "SE:ORGNR"}]

  async def test_reads_the_whole_supplier_register_the_same_way(self, site: ProviderSite) -> None:
    site.handler = lambda _url: [{"id": 2001, "name": "Leverantör AB", "organisationNumber": "5511223344", "closed": False}]
    [supplier] = (await fetcher.fetch_migration_page("bjornlunden", "token", "user-key", "suppliers", 1))["items"]
    [path] = site.paths
    assert path.endswith("/supplier")
    assert supplier["party"]["name"] == "Leverantör AB"

  async def test_walks_the_customer_invoice_batch_in_1000_row_pages_until_total_pages(self, site: ProviderSite) -> None:
    def invoice(n: int) -> dict[str, Any]:
      return {"entityId": 90000 + n, "invoiceNumber": n, "invoiceDate": "2025-11-01", "currency": "SEK", "amountInLocalCurrency": 100 * n, "paid": False}

    def serve(url: httpx.URL) -> Any:
      page = int(url.params["page"])
      return {"pageRequested": page, "totalPages": 2, "totalRows": 3, "data": [invoice(1), invoice(2)] if page == 1 else [invoice(3)]}

    site.handler = serve
    invoices = await fetcher.fetch_sales_invoices_direct("bjornlunden", "token", "user-key")
    assert [(url.params["page"], url.params["rows"]) for url in site.requests] == [("1", "1000"), ("2", "1000")]
    assert [dto["invoiceNumber"] for dto in invoices] == ["1", "2", "3"]


COMPANY = "ea9ee4dd-fae3-4aec-a7db-6fc9cc1f8135"
BASE = f"/v1/companies/{COMPANY}"
CUSTOMER = {"id": "55c899c5-82b2-47fa-9c51-e35fc9b26443", "name": "customer 1"}
PRODUCT = {"id": 1, "description": "Product 1", "quantity": 2, "unitPrice": 100, "taxRate": 25}
INVOICE: dict[str, Any] = {
  "id": "a419cf69-db6f-4de9-992c-b1a60942a443",
  "invoiceNumber": "IN-2024-001",
  "status": "credited",
  "invoiceDate": "2024-10-01",
  "dueDate": "2024-10-31",
  "currency": "SEK",
  "totalAmount": 6375,
  "totalTax": 1275,
  "paidAmount": 0,
  "customerRef": CUSTOMER,
  "lineItems": [PRODUCT],
  "creditNoteRefs": [{"id": "b529df79-eb7f-5ef0-a8dc-c2b71f953554"}],
}
SECOND_INVOICE = {**INVOICE, "id": "c0ffee00-0000-4000-8000-000000000002", "invoiceNumber": "IN-2024-002", "status": "paid", "creditNoteRefs": []}
CREDITED = {"id": INVOICE["id"], "invoiceNumber": "IN-2024-001"}
CREDIT_NOTE: dict[str, Any] = {
  "id": "b529df79-eb7f-5ef0-a8dc-c2b71f953554",
  "status": "published",
  "invoiceNumber": "CN-2024-001",
  "invoiceRef": CREDITED,
  "customerRef": CUSTOMER,
  "currency": "SEK",
  "currencyRate": 1,
  "totalAmount": 6375,
  "totalTax": 1275,
  "paidAmount": 0,
  "creditDate": "2024-10-15",
  "dueDate": "2024-11-15",
  "lineItems": [PRODUCT, {"id": 2, "description": "Installation work", "unitType": "hour", "quantity": 10, "unitPrice": 500, "taxRate": 25}],
}
# The same credit note as /invoices lists it: status credit, and no word of the credited invoice.
CREDIT_AS_INVOICE = {key: value for key, value in CREDIT_NOTE.items() if key not in ("creditDate", "invoiceRef")} | {
  "status": "credit",
  "invoiceDate": "2024-10-15",
}


def bokio_page(items: list[Any], page: int = 1, total_pages: int | None = None, total: int | None = None) -> dict[str, Any]:
  pages = int(bool(items)) if total_pages is None else total_pages
  return {"items": items, "currentPage": page, "totalPages": pages, "totalItems": len(items) if total is None else total}


def bokio(**routes: Any) -> Callable[[httpx.URL], Any]:
  """The answers by the path below the company, a dash written as an underscore; anything else is a 404."""
  answers = {f"{BASE}/{name.replace('_', '-')}": answer for name, answer in routes.items()}
  return lambda url: answers.get(url.path, (404, ""))


class TestBokioSalesRegister:
  """Bokio's kreditfakturor are a resource beside /invoices, and only there name the credited invoice."""

  async def test_lists_the_credit_notes_beside_the_invoices_first_and_typed_381(self, site: ProviderSite) -> None:
    site.handler = bokio(invoices=bokio_page([INVOICE]), credit_notes=bokio_page([CREDIT_NOTE]))
    credit, invoice = await fetcher.fetch_sales_invoices_direct("bokio", "tok", COMPANY)
    assert f"{BASE}/credit-notes?page=1&pageSize=100" in [url.raw_path.decode() for url in site.requests]
    assert (credit["invoiceNumber"], credit["invoiceTypeCode"], credit["issueDate"], credit["status"]) == ("CN-2024-001", "381", "2024-10-15", "credited")
    assert credit["creditedInvoiceRef"] == CREDITED
    assert (invoice["invoiceNumber"], invoice["status"], invoice.get("invoiceTypeCode")) == ("IN-2024-001", "credited", None)

  async def test_prefers_the_credit_notes_form_of_a_document_both_endpoints_list(self, site: ProviderSite) -> None:
    site.handler = bokio(invoices=bokio_page([INVOICE, CREDIT_AS_INVOICE]), credit_notes=bokio_page([CREDIT_NOTE]))
    result = await fetcher.fetch_sales_invoices_direct("bokio", "tok", COMPANY)
    assert [(dto["id"], dto.get("creditedInvoiceRef")) for dto in result] == [(CREDIT_NOTE["id"], CREDITED), (INVOICE["id"], None)]

  async def test_still_types_an_invoices_row_of_status_credit_that_credit_notes_does_not_list(self, site: ProviderSite) -> None:
    site.handler = bokio(invoices=bokio_page([CREDIT_AS_INVOICE]), credit_notes=bokio_page([]))
    [only] = await fetcher.fetch_sales_invoices_direct("bokio", "tok", COMPANY)
    assert (only["invoiceTypeCode"], only["status"], only.get("creditedInvoiceRef")) == ("381", "credited", None)

  async def test_reads_a_404_on_credit_notes_as_an_absent_resource(self, site: ProviderSite) -> None:
    site.handler = bokio(invoices=bokio_page([INVOICE]))
    assert [dto["invoiceNumber"] for dto in await fetcher.fetch_sales_invoices_direct("bokio", "tok", COMPANY)] == ["IN-2024-001"]

  async def test_propagates_a_refused_credit_notes_scope(self, site: ProviderSite) -> None:
    site.handler = bokio(invoices=bokio_page([INVOICE]), credit_notes=(403, ""))
    with pytest.raises(BokioApiError) as refused:
      await fetcher.fetch_sales_invoices_direct("bokio", "tok", COMPANY)
    assert refused.value.status_code == 403

  async def test_rides_the_whole_credit_note_register_on_page_1_ahead_of_the_invoices_and_only_there(self, site: ProviderSite) -> None:
    def serve(url: httpx.URL) -> Any:
      page = int(url.params["page"])
      return bokio(invoices=bokio_page([INVOICE if page == 1 else SECOND_INVOICE], page, 2, 2), credit_notes=bokio_page([CREDIT_NOTE]))(url)

    site.handler = serve
    first = await fetcher.fetch_migration_page("bokio", "tok", COMPANY, "salesInvoices", 1)
    assert [(dto["invoiceNumber"], dto.get("invoiceTypeCode")) for dto in first["items"]] == [("CN-2024-001", "381"), ("IN-2024-001", None)]
    assert (first["nextPage"], first["total"]) == (2, 3)
    second = await fetcher.fetch_migration_page("bokio", "tok", COMPANY, "salesInvoices", 2)
    assert [dto["invoiceNumber"] for dto in second["items"]] == ["IN-2024-002"]
    assert second["nextPage"] is None
    assert site.paths.count(f"{BASE}/credit-notes") == 1

  async def test_leaves_the_supplier_invoice_page_alone(self, site: ProviderSite) -> None:
    site.handler = bokio(supplier_invoices=bokio_page([]))
    await fetcher.fetch_migration_page("bokio", "tok", COMPANY, "supplierInvoices", 1)
    assert site.paths == [f"{BASE}/supplier-invoices"]

  async def test_hydrates_a_credit_note_from_credit_notes_and_keeps_its_type_and_reference(self, site: ProviderSite) -> None:
    short = map_bokio_to_sales_invoice({key: value for key, value in CREDIT_NOTE.items() if key not in ("lineItems", "totalTax")})
    assert short["lines"] == []
    site.handler = lambda url: CREDIT_NOTE if url.path == f"{BASE}/credit-notes/{CREDIT_NOTE['id']}" else (404, "")
    result = await fetcher.hydrate_sales_invoices("bokio", "tok", COMPANY, [short], 5_000)
    assert site.paths == [f"{BASE}/credit-notes/{CREDIT_NOTE['id']}"]
    assert result.unhydrated_ids == frozenset()
    [credit] = result.invoices
    assert (credit["invoiceTypeCode"], credit["creditedInvoiceRef"], len(credit["lines"])) == ("381", CREDITED, 2)

  async def test_asks_nothing_of_bokio_without_its_company(self, site: ProviderSite) -> None:
    assert await fetcher.fetch_sales_invoices_direct("bokio", "tok") == []
    assert await fetcher.fetch_supplier_invoices_direct("bokio", "tok") == []
    assert site.requests == []

  async def test_reads_a_404_on_supplier_invoices_as_an_absent_resource_and_a_403_as_a_refusal(self, site: ProviderSite) -> None:
    assert await fetcher.fetch_supplier_invoices_direct("bokio", "tok", COMPANY) == []
    site.handler = bokio(supplier_invoices=(403, ""))
    with pytest.raises(BokioApiError):
      await fetcher.fetch_supplier_invoices_direct("bokio", "tok", COMPANY)


class TestInvoiceCompletionDiscovery:
  async def test_keeps_bls_identity_apart_from_the_invoice_number_its_detail_endpoint_takes(self, clients: Clients) -> None:
    raw = {"entityId": "bl-entity", "invoiceNumber": 42, "invoiceDate": "2026-09-01"}
    clients.page.answer = page_of([raw], 3, 8, 8000)
    result = await fetcher.fetch_invoice_completion_page("bjornlunden", "token", "tenant", "invoices", 3)
    source = {"id": "bl-entity", "detailId": "42", "invoiceNumber": "42", "issueDate": "2026-09-01", "creditNote": False}
    assert result == {"sources": [source], "nextPage": 4, "nextPart": "invoices"}
    clients.detail.answer = raw
    detail = await fetcher.fetch_invoice_completion_detail("bjornlunden", "token", "tenant", source)
    assert detail is not None
    assert detail["id"] == "bl-entity"
    assert clients.detail.args == [("token", "tenant", "/customerinvoice/42")]

  async def test_checkpoints_the_move_to_bokios_credit_notes_without_fetching_them(self, clients: Clients) -> None:
    clients.page.answer = page_of([{"id": "invoice", "invoiceNumber": "42", "invoiceDate": "2026-09-01"}], 3, 3)
    result = await fetcher.fetch_invoice_completion_page("bokio", "token", "tenant", "invoices", 3)
    assert (result["nextPage"], result["nextPart"]) == (1, "creditNotes")
    assert [(source["id"], source["creditNote"]) for source in result["sources"]] == [("invoice", False)]
    assert clients.page.calls == [(("token", "tenant", "/invoices"), {"page": 3, "page_size": 100, "timeout_ms": TIMEOUT})]

  async def test_resumes_bokios_credit_pages_and_reads_the_matching_credit_detail(self, clients: Clients) -> None:
    raw = {"id": "credit", "creditNoteNumber": "43", "creditDate": "2026-09-01"}
    clients.page.answer = page_of([raw], 2, 4)
    result = await fetcher.fetch_invoice_completion_page("bokio", "token", "tenant", "creditNotes", 2)
    [source] = result["sources"]
    assert (result["nextPage"], result["nextPart"], source["id"], source["creditNote"]) == (3, "creditNotes", "credit", True)
    clients.detail.answer = raw
    await fetcher.fetch_invoice_completion_detail("bokio", "token", "tenant", source)
    assert clients.detail.args == [("token", "tenant", "/credit-notes/credit")]

  async def test_accepts_an_absent_credit_resource_but_no_missing_invoices_nor_a_rate_limit(self, clients: Clients) -> None:
    clients.page.answer = BokioApiError("not found", 404)
    result = await fetcher.fetch_invoice_completion_page("bokio", "token", "tenant", "creditNotes", 1)
    assert (result["sources"], result["nextPage"]) == ([], None)
    with pytest.raises(BokioApiError):
      await fetcher.fetch_invoice_completion_page("bokio", "token", "tenant", "invoices", 1)
    clients.page.answer = BokioApiError("limited", 429)
    with pytest.raises(BokioApiError):
      await fetcher.fetch_invoice_completion_page("bokio", "token", "tenant", "creditNotes", 1)

  async def test_does_not_accept_a_date_the_calendar_lacks_as_evidence(self, clients: Clients) -> None:
    days = ["2026-02-30", "invalid", "2026-09-01"]
    clients.page.answer = page_of([{"DocumentNumber": n, "InvoiceDate": day} for n, day in enumerate(days, 1)])
    result = await fetcher.fetch_invoice_completion_page("fortnox", "token", None, "invoices", 1)
    assert result["sources"] == [{"id": "3", "detailId": "3", "invoiceNumber": "3", "issueDate": "2026-09-01", "creditNote": False}]

  @pytest.mark.parametrize(("page", "total_pages"), [(1, 3), (2, 3)])
  async def test_does_not_accept_a_repeated_or_empty_bokio_page(self, clients: Clients, page: int, total_pages: int) -> None:
    clients.page.answer = page_of([], page, total_pages)
    with pytest.raises(RuntimeError, match="PAGE_MISMATCH"):
      await fetcher.fetch_invoice_completion_page("bokio", "token", "tenant", "invoices", 2)

  async def test_refuses_a_detail_it_cannot_ask_for(self, clients: Clients) -> None:
    with pytest.raises(RuntimeError, match="INVOICE_COMPLETION_DETAIL_UNSUPPORTED"):
      await fetcher.fetch_invoice_completion_detail("bokio", "token", None, {"id": "1", "detailId": "1", "creditNote": False})


class TestTheChartWithItsVatCodes:
  async def test_maps_every_fortnox_account_with_its_vat_code(self, clients: Clients) -> None:
    clients.paginated.answer = [
      {"Number": 3041, "Description": "Försäljn tjänst 25% sv", "VATCode": "MP1", "Active": True},
      {"Number": 4056, "Description": "Inköp varor EU", "VATCode": "IVEU", "Active": True},
      {"Number": 1930, "Description": "Bank", "Active": True},
    ]
    accounts = await fetcher.fetch_accounting_accounts_direct("fortnox", "tok")
    assert clients.paginated.calls == [(("tok", "/accounts", "Accounts"), {"page_size": 500})]
    assert [(account["accountNumber"], account.get("vatCode")) for account in accounts] == [("3041", "MP1"), ("4056", "IVEU"), ("1930", None)]

  async def test_propagates_a_fortnox_failure(self, clients: Clients) -> None:
    clients.paginated.answer = RuntimeError("Fortnox API error: 500")
    with pytest.raises(RuntimeError, match="500"):
      await fetcher.fetch_accounting_accounts_direct("fortnox", "tok")

  async def test_answers_nothing_for_the_providers_whose_codes_are_not_translated(self, clients: Clients) -> None:
    for provider in ("visma", "briox", "bokio", "bjornlunden", "wint"):
      assert await fetcher.fetch_accounting_accounts_direct(provider, "tok") == []
    assert clients.paginated.calls == []


@pytest.mark.parametrize("status", [403, 500])
async def test_the_company_read_raises_what_the_provider_answered(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
  """Swallowed into None, a Visma company without its API module looked like a company without details."""
  failure = VismaApiError(f"Visma API error: {status}", status, '{"DeveloperErrorMessage":"No access to module: api_standard"}')
  monkeypatch.setattr(company_information, "_visma_client", SimpleNamespace(get=Fake("get", [], failure)))
  with pytest.raises(VismaApiError) as raised:
    await company_information.fetch_company_info_direct("visma", "tok")
  assert raised.value is failure


async def test_names_exactly_the_providers_whose_underlag_the_import_fetches() -> None:
  """Visma: the customer invoices' own PDFs only."""
  asked = ("fortnox", "bokio", "visma", "briox", "bjornlunden", "wint", "", None)
  assert [provider for provider in asked if supports_underlag_import(provider)] == ["fortnox", "bokio", "visma"]
