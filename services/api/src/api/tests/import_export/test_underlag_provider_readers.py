"""Ports of the suites of the provider readers the underlag sweep reads through: src/lib/providers/
{bokio/__tests__/client,visma/__tests__/client,visma/__tests__/attachments,fortnox/__tests__/attachments}.test.ts, and of the
kept refusals, src/extensions/general/arcim-migration/lib/__tests__/customer-invoice-copy-refusals.test.ts."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import pytest
from api.auth import rate_limit_http
from api.common import fetch as fetch_module
from api.common.abort import AbortSignal, timeout_error
from api.migration_providers import customer_invoice_copy_refusals as refusals
from api.migration_providers import fortnox_attachments as fortnox
from api.migration_providers.bokio_attachments import BokioVoucherRef, fetch_bokio_voucher_index
from api.migration_providers.bokio_client import (
  BOKIO_BASE_URL,
  BokioClient,
  BokioResponseError,
  bokio_error_code,
  normalize_bokio_access_token,
  unwrap_bokio_company_information,
)
from api.migration_providers.briox_client import BrioxClient
from api.migration_providers.briox_mapper import map_briox_to_company_information
from api.migration_providers.customer_invoice_copy_refusals import CopyRefusal
from api.migration_providers.fortnox_attachments import FortnoxBookingVoucher as Voucher
from api.migration_providers.fortnox_attachments import FortnoxFinancialYear, FortnoxSupplierInvoiceBooking
from api.migration_providers.provider_errors import BokioApiError, FortnoxApiError, is_bokio_price_plan_error
from api.migration_providers.provider_http import BinaryResource
from api.migration_providers.visma_attachments import VismaFileDownloadError, fetch_visma_invoice_pdf, visma_temporary_file_url
from api.migration_providers.visma_client import VismaClient
from api.models.user import User
from api.tests.import_export.arcim import Fake
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

COMPANY = "9b408943-7a1e-47ac-85a7-ac52b2c210d3"


class Wire:
  """The replaced fetch: queued answers and the requests they answered."""

  def __init__(self) -> None:
    self.answers: list[httpx.Response] = []
    self.requests: list[tuple[str, dict[str, Any]]] = []

  def answer(self, status: int = 200, *, body: Any = None, **response: Any) -> None:
    self.answers.append(
      httpx.Response(status, request=httpx.Request("GET", "https://provider.test"), **({"json": body} if body is not None else {}), **response)
    )

  async def fetch(self, url: str, init: dict[str, Any] | None = None) -> httpx.Response:
    self.requests.append((str(url), init or {}))
    return self.answers.pop(0)

  def query(self, index: int) -> dict[str, list[str]]:
    return parse_qs(urlsplit(self.requests[index][0]).query)


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
  wire = Wire()
  monkeypatch.setattr(fetch_module, "fetch", wire.fetch)
  monkeypatch.setattr(rate_limit_http, "get_redis", lambda: None)
  return wire


@pytest.mark.asyncio
class TestBokioClient:
  async def test_probes_the_v1_company_information_and_unwraps_it(self, wire: Wire) -> None:
    assert BOKIO_BASE_URL == "https://api.bokio.se/v1"
    company = {"id": COMPANY, "name": "Testbolaget AB", "organizationNumber": "556677-8899"}
    wire.answer(body={"companyInformation": company})
    assert await BokioClient().get_company("integration-token", COMPANY) == company
    [(url, init)] = wire.requests
    assert url == f"{BOKIO_BASE_URL}/companies/{COMPANY}/company-information"
    assert init["headers"] == {"Accept": "application/json", "Authorization": "Bearer integration-token"}

  async def test_normalizes_a_pasted_bearer_header_once(self, wire: Wire) -> None:
    wire.answer(body={"companyInformation": {"id": COMPANY}})
    await BokioClient().get_company("  bEaReR copied-token==\r\n", f"  {COMPANY}  ")
    [(url, init)] = wire.requests
    assert init["headers"]["Authorization"] == "Bearer copied-token=="
    assert f"/companies/{COMPANY}/" in url

  async def test_answers_none_for_an_unknown_company(self, wire: Wire) -> None:
    wire.answer(404)
    assert await BokioClient().get_company("integration-token", COMPANY) is None

  @pytest.mark.parametrize("status", [400, 401, 403])
  async def test_keeps_a_refusal_as_a_bokio_api_error(self, wire: Wire, status: int) -> None:
    wire.answer(status)
    with pytest.raises(BokioApiError) as raised:
      await BokioClient().get_company("integration-token", COMPANY)
    assert raised.value.status_code == status

  async def test_accepts_the_flat_company_the_live_api_answers(self, wire: Wire) -> None:
    company = {"id": COMPANY, "name": "Testbolaget AB", "organizationNumber": "5566778899", "address": {"city": "STOCKHOLM"}}
    wire.answer(body=company)
    assert await BokioClient().get_company("integration-token", COMPANY) == company

  @pytest.mark.parametrize(
    "body",
    [
      {},
      {"companyInformation": None},
      {"companyInformation": {}},
      {"companyInformation": {"foo": "bar"}},
      [],
      {"items": [], "totalItems": 0, "totalPages": 0, "currentPage": 1},
    ],
  )
  async def test_keeps_an_unusable_body_distinct_from_a_404(self, wire: Wire, body: Any) -> None:
    wire.answer(body=body)
    with pytest.raises(BokioResponseError):
      await BokioClient().get_company("integration-token", COMPANY)

  async def test_strips_control_characters_from_the_body(self, wire: Wire) -> None:
    wire.answer(body={"items": [{"invoiceNumber": "B00CEDB7-00\x0002", "note": "rad 1\nrad 2\x07"}]})
    assert (await BokioClient().get("t", "/x"))["items"] == [{"invoiceNumber": "B00CEDB7-0002", "note": "rad 1\nrad 2"}]

  async def test_keeps_the_body_of_a_plan_refusal_and_asks_once(self, wire: Wire) -> None:
    wire.answer(403, content=PLAN_BODY_ERROR)
    with pytest.raises(BokioApiError) as raised:
      await BokioClient().get_company("integration-token", COMPANY)
    assert is_bokio_price_plan_error(raised.value)
    assert len(wire.requests) == 1

  async def test_reads_a_page_under_items_or_data(self, wire: Wire) -> None:
    wire.answer(body={"items": [{"id": "a"}], "totalItems": 3, "totalPages": 2, "currentPage": 2})
    wire.answer(body={"data": [{"id": "b"}]})
    first = await BokioClient().get_page("t", COMPANY, "/uploads", page=2, page_size=100)
    assert (first.items, first.page, first.total_pages, first.total_count) == ([{"id": "a"}], 2, 2, 3)
    assert wire.query(0) == {"page": ["2"], "pageSize": ["100"]}
    second = await BokioClient().get_page("t", COMPANY, "/uploads")
    assert (second.items, second.page, second.total_pages, second.total_count) == ([{"id": "b"}], 1, 1, 0)


class TestBokioBodies:
  def test_prefers_the_envelope_and_falls_back_to_a_flat_company(self) -> None:
    assert unwrap_bokio_company_information({"companyInformation": {"id": COMPANY}, "id": "outer"}) == {"id": COMPANY}
    assert unwrap_bokio_company_information({"id": COMPANY, "name": "Testbolaget AB"}) == {"id": COMPANY, "name": "Testbolaget AB"}

  @pytest.mark.parametrize(
    "body",
    [
      # A malformed envelope is never bypassed through the outer fields.
      {"companyInformation": {"foo": "bar"}, "id": COMPANY},
      {"companyInformation": {}, "name": "Outer AB"},
      None,
      "text",
      42,
      [],
      {},
      {"companyInformation": "nope"},
      {"companyInformation": {}},
      {"companyInformation": {"foo": "bar"}},
      {"companyInformation": [{"id": COMPANY}]},
      {"foo": "bar"},
    ],
  )
  def test_answers_none_for_anything_else(self, body: Any) -> None:
    assert unwrap_bokio_company_information(body) is None

  @pytest.mark.parametrize(
    ("pasted", "token"),
    [
      (" raw-token ", "raw-token"),
      ("Bearer copied-token", "copied-token"),
      (" bearer\tsecondary-token\n", "secondary-token"),
      ("token with spaces", "token with spaces"),
    ],
  )
  def test_normalizes_a_token(self, pasted: str, token: str) -> None:
    assert normalize_bokio_access_token(pasted) == token


# The documented plan refusal, and the same in the shape of Bokio's generic apiError (`code`).
PLAN_BODY_ERROR = json.dumps({"error": "price_plan_feature_required", "message": "This feature requires Integrations (API) or a Plus plan"})
PLAN_BODY_CODE = json.dumps({"code": "price_plan_feature_required", "message": "This feature requires a plan with API access"})


class TestBokioRefusals:
  @pytest.mark.parametrize("body", [PLAN_BODY_ERROR, PLAN_BODY_CODE])
  def test_recognises_a_plan_refusal(self, body: str) -> None:
    assert is_bokio_price_plan_error(BokioApiError("Bokio API error: 403", 403, body))
    assert bokio_error_code(body) == "price_plan_feature_required"

  @pytest.mark.parametrize(
    "error",
    [
      BokioApiError("x", 403, json.dumps({"code": "forbidden", "message": "Missing scope"})),
      BokioApiError("x", 403, "<html>Forbidden</html>"),
      BokioApiError("x", 403, ""),
      BokioApiError("x", 403),
      BokioApiError("x", 401, PLAN_BODY_ERROR),
      BokioApiError("x", 404, PLAN_BODY_ERROR),
      RuntimeError("price_plan_feature_required"),
      None,
    ],
  )
  def test_keeps_any_other_refusal_ordinary(self, error: object) -> None:
    assert not is_bokio_price_plan_error(error)

  @pytest.mark.parametrize(
    "body",
    [
      None,
      "",
      "Forbidden",
      "[]",
      json.dumps({"message": "Forbidden"}),
      json.dumps({"error": "Token abc123 is not valid for company x"}),
      json.dumps({"code": 403}),
    ],
  )
  def test_nothing_but_a_code_ever_reaches_a_log(self, body: str | None) -> None:
    assert bokio_error_code(body) is None


@pytest.mark.asyncio
class TestVismaClient:
  """eAccounting paginates with $page/$pagesize and silently ignores OData's $top/$skip: a client sending those got page 1
  over and over."""

  @staticmethod
  def page(wire: Wire, *ids: str, pages: int = 1) -> None:
    wire.answer(body={"Meta": {"TotalNumberOfPages": pages, "TotalNumberOfResults": len(ids)}, "Data": [{"Id": i} for i in ids]})

  async def test_sends_page_and_pagesize_never_top_and_skip(self, wire: Wire) -> None:
    self.page(wire, "a")
    await VismaClient().get_page("token", "/customers", page=2, page_size=100)
    assert wire.query(0) == {"$page": ["2"], "$pagesize": ["100"]}

  async def test_walks_every_page_once_in_order(self, wire: Wire) -> None:
    for ids in ("ab", "cd", "e"):
      self.page(wire, *ids, pages=3)
    assert [item["Id"] for item in await VismaClient().get_paginated("token", "/customerinvoices")] == list("abcde")
    assert [wire.query(index)["$page"] for index in range(3)] == [["1"], ["2"], ["3"]]

  async def test_stops_on_an_empty_page_whatever_meta_promises(self, wire: Wire) -> None:
    self.page(wire, "a", pages=99)
    self.page(wire, pages=99)
    assert len(await VismaClient().get_paginated("token", "/customers")) == 1
    assert len(wire.requests) == 2

  async def test_uses_the_callers_timeout_and_15_seconds_without_one(self, wire: Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[float] = []

    def timeout(ms: float) -> AbortSignal:
      asked.append(ms)
      return AbortSignal()

    monkeypatch.setattr(AbortSignal, "timeout", staticmethod(timeout))
    self.page(wire, "a")
    wire.answer(body={"Id": "a"})
    await VismaClient().get_page("token", "/supplierinvoices", page=4, page_size=1000, timeout_ms=60_000)
    await VismaClient().get("token", "/supplierinvoices/a")
    assert asked == [60_000, 15_000]


STORAGE = "https://eaccountingstoragese.vismaonline.com/temp/fileanonymous/0b6f5a3e"


class TestVismaTemporaryFileUrl:
  """The link Visma answers with is followed only into its own storage, over https."""

  @pytest.mark.parametrize("answer", [{"TemporaryUrl": STORAGE}, {"Url": STORAGE}, {"TemporaryUrl": "", "Url": STORAGE}])
  def test_reads_either_name(self, answer: dict[str, str]) -> None:
    assert visma_temporary_file_url(answer) == STORAGE

  @pytest.mark.parametrize(
    "raw",
    [
      "http://eaccountingstoragese.vismaonline.com/temp/x",
      "https://files.example.com/temp/x",
      "https://vismaonline.com.example.com/temp/x",
      "https://evilvismaonline.com/temp/x",
      "https://user:pass@eaccountingstoragese.vismaonline.com/temp/x",
      "https://files.example.com\\@eaccountingstoragese.vismaonline.com/x",
      "",
      "temp/fileanonymous/x",
    ],
  )
  def test_names_no_link_outside_the_storage(self, raw: str) -> None:
    assert visma_temporary_file_url({"TemporaryUrl": raw}) is None

  @pytest.mark.parametrize("answer", [None, STORAGE, {"Id": "x"}])
  def test_names_no_link_for_an_answer_without_one(self, answer: Any) -> None:
    assert visma_temporary_file_url(answer) is None


class StubClient:
  """A provider client whose reads are Fakes."""

  def __init__(self, **answers: Any) -> None:
    for name, answer in answers.items():
      fake = Fake(name, [])
      # A plain tuple is one answer per call; a BinaryResource is one too, but is itself the answer.
      queued = type(answer) is tuple
      fake.once = list(answer) if queued else []
      fake.answer = None if queued else answer
      setattr(self, name, fake)

  def __getattr__(self, name: str) -> Any:
    raise AttributeError(name)


def client(**answers: Any) -> Any:
  return StubClient(**answers)


@pytest.mark.asyncio
class TestFetchVismaInvoicePdf:
  async def test_reads_the_link_without_our_token_or_a_redirect(self, wire: Wire) -> None:
    visma = client(get={"TemporaryUrl": STORAGE})
    wire.answer(content=b"%PDF", headers={"content-type": "application/pdf"})
    assert await fetch_visma_invoice_pdf(visma, "visma-token", "a1b2/c3") == BinaryResource(b"%PDF", "application/pdf")
    assert visma.get.args == [("visma-token", "/customerinvoices/a1b2%2Fc3/pdf")]
    [(url, init)] = wire.requests
    assert (url, init["redirect"], init.get("headers")) == (STORAGE, "error", None)

  async def test_reads_nothing_without_a_link_into_the_storage(self, wire: Wire) -> None:
    with pytest.raises(VismaFileDownloadError, match="^VISMA_INVOICE_PDF_LINK_MISSING$"):
      await fetch_visma_invoice_pdf(client(get={"TemporaryUrl": "https://files.example.com/x"}), "visma-token", "inv")
    assert wire.requests == []

  async def test_fails_the_one_invoice_when_the_link_is_gone(self, wire: Wire) -> None:
    wire.answer(404, content=b"gone")
    with pytest.raises(VismaFileDownloadError) as raised:
      await fetch_visma_invoice_pdf(client(get={"TemporaryUrl": STORAGE}), "visma-token", "inv")
    assert raised.value.status_code == 404
    assert len(wire.requests) == 1

  async def test_refuses_a_body_far_larger_than_an_invoice(self, wire: Wire) -> None:
    wire.answer(content=b"x", headers={"content-length": str(50 * 1024 * 1024)})
    with pytest.raises(VismaFileDownloadError, match="^VISMA_INVOICE_PDF_TOO_LARGE$"):
      await fetch_visma_invoice_pdf(client(get={"TemporaryUrl": STORAGE}), "visma-token", "inv")


FORBIDDEN = FortnoxApiError("forbidden", 403)
NOT_FOUND = FortnoxApiError("not found", 404)
BAD_REQUEST = FortnoxApiError("Fortnox API error: 400 Bad Request", 400, "")


def ref(series: str, number: Any, reference: str = "SUPPLIERINVOICE", year: int = 5) -> dict[str, Any]:
  return {"Number": number, "Series": series, "ReferenceType": reference, "Year": year}


@pytest.mark.asyncio
class TestFortnoxAttachments:
  async def test_maps_financial_years_and_skips_malformed_rows(self) -> None:
    api = client(
      get_paginated=[
        {"Id": 3, "FromDate": "2021-01-01", "ToDate": "2021-12-31"},
        {"Id": "4", "FromDate": "2022-01-01", "ToDate": "2022-12-31", "AccountingMethod": "CASH"},
        {"Id": 5, "FromDate": "2023-01-01", "ToDate": "2023-12-31", "AccountingMethod": "ACCRUAL"},
        {"Id": 6, "FromDate": "2024-01-01", "ToDate": "2024-12-31", "AccountingMethod": "SOMETHING"},
        {"Id": None, "FromDate": "2025-01-01", "ToDate": "2025-12-31"},
      ]
    )
    assert await fortnox.fetch_fortnox_financial_years(api, "token") == [
      FortnoxFinancialYear(3, "2021-01-01", "2021-12-31"),
      FortnoxFinancialYear(4, "2022-01-01", "2022-12-31", "CASH"),
      FortnoxFinancialYear(5, "2023-01-01", "2023-12-31", "ACCRUAL"),
      FortnoxFinancialYear(6, "2024-01-01", "2024-12-31"),
    ]
    assert api.get_paginated.calls == [(("token", "/financialyears", "FinancialYears"), {"page_size": 500})]

  A12 = {"FileId": "file-1", "Name": "kvitto.pdf", "VoucherSeries": "A", "VoucherNumber": "12", "VoucherYear": "3"}
  B7 = {"FileId": "file-2", "Name": " faktura.png ", "VoucherSeries": "B", "VoucherNumber": 7, "VoucherYear": 4}
  MAPPED = [
    fortnox.FortnoxFileConnection("file-1", "kvitto.pdf", Voucher("A", 12, 3)),
    fortnox.FortnoxFileConnection("file-2", "faktura.png", Voucher("B", 7, 4)),
  ]

  async def test_reads_file_connections_per_year_deduplicated(self) -> None:
    malformed = {"FileId": "", "VoucherSeries": "A", "VoucherNumber": "13", "VoucherYear": "3"}
    api = client(get_paginated=([self.A12, self.A12, malformed], [self.B7]))
    assert await fortnox.fetch_fortnox_file_connections(api, "token", [3, 4]) == self.MAPPED
    assert [args[1] for args in api.get_paginated.args] == ["/voucherfileconnections?financialyear=3", "/voucherfileconnections?financialyear=4"]

  async def test_falls_back_to_one_unfiltered_listing_when_the_filter_is_refused(self) -> None:
    other_year = {"FileId": "file-9", "Name": "gammalt.pdf", "VoucherSeries": "A", "VoucherNumber": 1, "VoucherYear": 1}
    api = client(get_paginated=(BAD_REQUEST, [self.A12, self.B7, other_year]))
    assert await fortnox.fetch_fortnox_file_connections(api, "token", [3, 4]) == self.MAPPED
    assert [args[1] for args in api.get_paginated.args] == ["/voucherfileconnections?financialyear=3", "/voucherfileconnections"]

  @pytest.mark.parametrize("answers", [(BAD_REQUEST, FORBIDDEN), (FORBIDDEN,)], ids=["fallback refused", "not a 400"])
  async def test_propagates_a_refusal(self, answers: tuple[Exception, ...]) -> None:
    api = client(get_paginated=answers)
    with pytest.raises(FortnoxApiError) as raised:
      await fortnox.fetch_fortnox_file_connections(api, "token", [3])
    assert raised.value is FORBIDDEN
    assert len(api.get_paginated.calls) == len(answers)

  FILE = BinaryResource(b"xx", "application/pdf")

  async def test_downloads_through_the_archive_path(self) -> None:
    api = client(get_binary=self.FILE)
    assert await fortnox.download_fortnox_archive_file(api, "token", "file-1") is self.FILE
    assert api.get_binary.args == [("token", "/archive/file-1")]

  async def test_retries_the_query_form_once_after_a_404(self) -> None:
    api = client(get_binary=(NOT_FOUND, self.FILE))
    assert await fortnox.download_fortnox_archive_file(api, "token", "file-1") is self.FILE
    assert api.get_binary.args == [("token", "/archive/file-1"), ("token", "/archive/?fileid=file-1")]

  async def test_does_not_try_the_fallback_for_another_failure(self) -> None:
    api = client(get_binary=FortnoxApiError("server error", 500))
    with pytest.raises(FortnoxApiError, match="server error"):
      await fortnox.download_fortnox_archive_file(api, "token", "file-1")
    assert len(api.get_binary.calls) == 1

  async def test_lists_supplier_invoice_files_by_lopnummer(self) -> None:
    row = {"FileId": "file-1", "Name": " faktura.pdf ", "SupplierInvoiceNumber": "112"}
    api = client(
      get_paginated=[
        row,
        row,
        {"FileId": "file-2", "Name": "", "SupplierInvoiceNumber": 113},
        {"FileId": "", "SupplierInvoiceNumber": "114"},
        {"FileId": "file-3", "SupplierInvoiceNumber": "F-115"},
      ]
    )
    assert await fortnox.fetch_fortnox_supplier_invoice_file_connections(api, "token") == [
      fortnox.FortnoxSupplierInvoiceFileConnection("file-1", "faktura.pdf", "112"),
      fortnox.FortnoxSupplierInvoiceFileConnection("file-2", None, "113"),
    ]

  async def test_reads_the_booking_from_the_list_only_when_one_voucher_names_it(self) -> None:
    payment = ref("E", 9, "SUPPLIERPAYMENT")
    api = client(
      get_paginated=[
        {"GivenNumber": "112", "Booked": True, "Vouchers": [payment, ref("D", 17)]},
        {"GivenNumber": "113", "Booked": True},
        {"GivenNumber": 114, "Booked": True, "Vouchers": [ref("D", 3), ref("D", 4)]},
        {"GivenNumber": "115", "Booked": False, "Vouchers": []},
        {"GivenNumber": "116", "Booked": True, "Cancel": True},
        {"GivenNumber": "117", "Booked": True, "Vouchers": [ref("D", 0)]},
        # Kontantmetoden: booked on the payment alone, and only the detail form says whether it is paid in full.
        {"GivenNumber": "120", "Booked": False, "Vouchers": [payment]},
        {"GivenNumber": "121", "Booked": True, "Vouchers": [payment]},
        {"GivenNumber": "122", "Booked": False, "Cancel": True, "Vouchers": [payment]},
      ]
    )
    bookings = await fortnox.fetch_fortnox_supplier_invoice_bookings(api, "token")
    assert bookings.pop("112") == FortnoxSupplierInvoiceBooking("booked", Voucher("D", 17, 5))
    assert {number: booking.state for number, booking in bookings.items()} == {
      "113": "unknown",
      "114": "unknown",
      "115": "unbooked",
      "116": "unbooked",
      "117": "unknown",
      "120": "unknown",
      "121": "unknown",
      "122": "unbooked",
    }
    # A 500-item page of whole invoices outlasted the 15 s request timeout (crm#1642).
    assert api.get_paginated.calls == [(("token", "/supplierinvoices", "SupplierInvoices"), {"page_size": 100})]

  @pytest.mark.parametrize(
    ("answer", "voucher"),
    [
      ({"SupplierInvoice": {"VoucherSeries": "D", "VoucherNumber": "3", "VoucherYear": 6}}, Voucher("D", 3, 6)),
      ({"SupplierInvoice": {"VoucherSeries": "D", "VoucherNumber": 0, "VoucherYear": 6}}, None),
      ({"SupplierInvoice": {"Cancelled": True, "VoucherSeries": "D", "VoucherNumber": 8, "VoucherYear": 6}}, None),
      ({"SupplierInvoice": {"Vouchers": [ref("D", 3, year=6), ref("E", 9, "SUPPLIERPAYMENT", 6)]}}, Voucher("D", 3, 6)),
      (NOT_FOUND, None),
    ],
    ids=["top level", "never booked", "cancelled", "vouchers", "gone"],
  )
  async def test_reads_the_booking_from_the_detail_form(self, answer: Any, voucher: Voucher | None) -> None:
    api = client(get=answer)
    assert await fortnox.fetch_fortnox_supplier_invoice_booking_voucher(api, "token", "113") == voucher
    assert api.get.args == [("token", "/supplierinvoices/113")]

  PAID = ref("E", 9, "SUPPLIERPAYMENT", 6)

  @pytest.mark.parametrize(
    ("extra", "taken"),
    [
      ({}, True),
      ({"Balance": 400}, False),
      # That payment cleared 2440, it did not book the purchase.
      ({"Vouchers": [ref("E", 9, "SUPPLIERPAYMENT", 5)]}, False),
      ({"Vouchers": [PAID, ref("E", 10, "SUPPLIERPAYMENT", 6)]}, False),
      ({"Vouchers": [ref("D", 0, year=6), PAID]}, False),
      ({"Balance": None}, False),
      ({"Total": -1000, "Balance": -600}, False),
      ({"Booked": True}, False),
      ({"Total": -1000, "Balance": 0}, True),
      ({"Balance": 500, "VoucherSeries": "E", "VoucherNumber": 9}, False),
    ],
    ids=[
      "paid in full",
      "first instalment",
      "faktureringsmetod year",
      "two payments",
      "booking not singled out",
      "no balance",
      "part-refunded credit note",
      "marked booked",
      "refunded credit note",
      "voucher at the top",
    ],
  )
  async def test_takes_the_one_payment_of_a_paid_invoice_in_a_kontantmetod_year(self, extra: dict[str, Any], taken: bool) -> None:
    invoice = {"Booked": False, "VoucherSeries": "D", "VoucherNumber": 0, "VoucherYear": 6, "Balance": 0, "Vouchers": [self.PAID], **extra}
    voucher = await fortnox.fetch_fortnox_supplier_invoice_booking_voucher(client(get={"SupplierInvoice": invoice}), "token", "120", {6})
    assert voucher == (Voucher("E", 9, 6) if taken else None)

  @pytest.mark.parametrize("read", [fortnox.fetch_fortnox_supplier_invoice_booking_voucher, fortnox.fetch_fortnox_invoice_booking_voucher])
  async def test_propagates_a_refused_detail_form(self, read: Callable[..., Any]) -> None:
    with pytest.raises(FortnoxApiError) as raised:
      await read(client(get=FORBIDDEN), "token", "113")
    assert raised.value is FORBIDDEN

  @pytest.mark.parametrize(
    ("answer", "voucher"),
    [
      ({"Invoice": {"VoucherSeries": "B", "VoucherNumber": "7", "VoucherYear": 6}}, Voucher("B", 7, 6)),
      ({"Invoice": {"VoucherSeries": "B", "VoucherNumber": 0, "VoucherYear": 6}}, None),
      ({"Invoice": {"Cancelled": True, "VoucherSeries": "B", "VoucherNumber": 9, "VoucherYear": 6}}, None),
      # No year: the number alone repeats every year.
      ({"Invoice": {"VoucherSeries": "B", "VoucherNumber": 10}}, None),
      (NOT_FOUND, None),
    ],
  )
  async def test_reads_a_customer_invoices_booking_from_its_detail_form(self, answer: Any, voucher: Voucher | None) -> None:
    api = client(get=answer)
    assert await fortnox.fetch_fortnox_invoice_booking_voucher(api, "token", "1001") == voucher
    assert api.get.args == [("token", "/invoices/1001")]

  async def test_fetches_a_customer_invoice_through_the_preview_never_print(self) -> None:
    api = client(get_binary=self.FILE)
    assert await fortnox.fetch_fortnox_invoice_preview(api, "token", "1001") is self.FILE
    assert api.get_binary.args == [("token", "/invoices/1001/preview")]


NOW = datetime(2026, 11, 13, 2, tzinfo=UTC).timestamp() * 1000


def at(ms_before: float) -> str:
  return datetime.fromtimestamp((NOW - ms_before) / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def refusal(**over: Any) -> CopyRefusal:
  return {"status": 400, "code": "2000999", "message": "Kan inte skapa utskrift.", "at": at(60_000), **over}  # type: ignore[typeddict-item]


EXPIRED = refusal(at=at(refusals.COPY_REFUSAL_RETRY_AFTER_MS + 1))


class TestCopyRefusals:
  def test_keeps_the_status_code_and_sentence_of_a_client_error(self) -> None:
    body = json.dumps({"ErrorInformation": {"error": 1, "message": "Kan inte skapa utskrift.", "code": 2000999}})
    assert refusals.permanent_copy_refusal(FortnoxApiError("400", 400, body), NOW) == refusal(at="2026-11-13T02:00:00.000Z")

  def test_reads_a_body_without_a_code_or_a_sentence(self) -> None:
    assert refusals.permanent_copy_refusal(FortnoxApiError("gone", 404), NOW) == {"status": 404, "code": None, "message": None, "at": at(0)}

  @pytest.mark.parametrize("error", [*(FortnoxApiError("x", s) for s in (401, 408, 425, 429, 500, 502, 503)), RuntimeError("NOT_PDF"), timeout_error()])
  def test_is_not_final_when_a_later_call_may_be_answered(self, error: Exception) -> None:
    assert refusals.permanent_copy_refusal(error, NOW) is None

  def test_answers_the_accounts_refusals_inside_the_retry_window(self) -> None:
    stored = {"acct": {"1001": refusal(), "1002": EXPIRED, "1003": {"status": "x"}}, "other": {"2001": refusal()}}
    assert list(refusals.current_copy_refusals(stored, "acct", NOW)) == ["1001"]

  @pytest.mark.parametrize("stored", [None, "x", {"acct": "x"}])
  def test_answers_nothing_for_a_value_it_does_not_know(self, stored: Any) -> None:
    assert refusals.current_copy_refusals(stored, "acct", NOW) == {}

  def test_groups_the_answers_most_common_first(self) -> None:
    gone = refusal(status=404, code=None, message=None)
    assert refusals.copy_refusal_causes([gone, refusal(), refusal()]) == [
      {"status": 400, "code": "2000999", "message": "Kan inte skapa utskrift.", "count": 2},
      {"status": 404, "code": None, "message": None, "count": 1},
    ]


@pytest.mark.asyncio
class TestKeptCopyRefusals:
  async def store(self, session: AsyncSession, user: User, company: UUID, value: Any) -> None:
    await session.execute(
      text("""
        INSERT INTO extension_data (user_id, company_id, extension_id, key, value)
        VALUES (:u, :c, 'arcim-migration', :k, CAST(:v AS jsonb))
      """),
      {"u": user.id, "c": company, "k": refusals.CUSTOMER_INVOICE_COPY_REFUSALS_KEY, "v": json.dumps(value)},
    )

  async def keep(self, session: AsyncSession, user: User, company: UUID, added: dict[str, CopyRefusal], settled: set[str]) -> dict[str, Any]:
    await refusals.keep_copy_refusals(session, company_id=str(company), user_id=str(user.id), account_key="acct", added=added, settled=settled, now_ms=NOW)
    return (await session.execute(text("SELECT value FROM extension_data WHERE company_id = :c"), {"c": company})).scalar_one()

  async def test_adds_for_this_account_only_and_drops_expired_and_settled(self, session: AsyncSession, user: User, company: UUID) -> None:
    await self.store(session, user, company, {"acct": {"1001": refusal(), "1002": EXPIRED, "1003": refusal()}, "other": {"2001": refusal()}})
    value = await self.keep(session, user, company, {"1004": refusal(status=404)}, {"1003"})
    assert sorted(value["acct"]) == ["1001", "1004"]
    assert value["other"] == {"2001": refusal()}
    assert sorted(await refusals.read_copy_refusals(session, str(company), "acct", NOW)) == ["1001", "1004"]

  async def test_stops_keeping_at_the_cap(self, session: AsyncSession, user: User, company: UUID) -> None:
    full = {str(number): refusal() for number in range(1, refusals.MAX_KEPT_COPY_REFUSALS + 1)}
    await self.store(session, user, company, {"acct": full})
    value = await self.keep(session, user, company, {"999999": refusal()}, set())
    assert len(value["acct"]) == refusals.MAX_KEPT_COPY_REFUSALS
    assert "999999" not in value["acct"]

  async def test_raises_when_the_store_cannot_be_read(self, session: AsyncSession) -> None:
    with pytest.raises(RuntimeError, match="customer invoice copy refusals not read: "):
      await refusals.read_copy_refusals(session, "not-a-uuid", "acct", NOW)


@pytest.mark.asyncio
class TestAnswersOfAnUnexpectedShape:
  """What the TS read as undefined is skipped or refused as the provider's error, never a crash."""

  @pytest.mark.parametrize(
    "entry, expected",
    [
      ({"id": "j", "journalEntryNumber": 33, "date": "2026-01-05"}, None),
      ({"id": "j", "journalEntryNumber": "V33"}, BokioVoucherRef("V", 33, None)),
      ({"id": "j", "date": "2026-01-05"}, None),
    ],
  )
  async def test_a_bokio_entry_with_a_numeric_number_or_no_date(self, wire: Wire, entry: dict[str, Any], expected: BokioVoucherRef | None) -> None:
    page = {"items": [entry], "currentPage": 1, "totalPages": 1, "totalItems": 1}
    wire.answer(body=page)
    index = await fetch_bokio_voucher_index(BokioClient(), "t", COMPANY)
    assert index == ({"j": expected} if expected else {})

  async def test_a_bokio_page_that_is_a_bare_list_has_no_items(self, wire: Wire) -> None:
    wire.answer(body=[{"id": "1"}])
    assert (await BokioClient().get_page("t", COMPANY, "/uploads")).items == []

  @pytest.mark.parametrize("body", [[], {"data": []}, {"data": {"financialyears": None}}])
  async def test_briox_years_are_none(self, wire: Wire, body: Any) -> None:
    wire.answer(body=body)
    assert await BrioxClient().list_financial_years("t") == []

  @pytest.mark.parametrize("body", [[], {"data": []}, {"data": {"customers": [], "metainformation": []}}])
  async def test_a_briox_page_is_empty(self, wire: Wire, body: Any) -> None:
    wire.answer(body=body)
    assert (await BrioxClient().get_page("t", "/customer", "customers")).items == []


@pytest.mark.parametrize("info", ["AB", [], {"accounts": "x"}, {"accounts": ["x"]}, {"accounts": [{"address": "Gatan 1"}]}])
def test_briox_company_information_of_an_odd_shape_names_nothing(info: Any) -> None:
  company = map_briox_to_company_information({"info": info})
  assert (company["companyName"], company["address"]) == ("", {})
