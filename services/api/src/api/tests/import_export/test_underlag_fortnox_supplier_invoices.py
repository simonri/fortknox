"""Port of src/extensions/general/arcim-migration/__tests__/import-documents-fortnox-supplier-invoices.test.ts (PH 176,
crm#1146): the Fortnox underlag sweep end to end against Fortnox's HTTP shapes. The real client and attachment readers run
against a `fetch` that answers like api.fortnox.se/3, so the paging, the list and detail forms of a supplier invoice and
the archive download are exercised as they arrive on the wire, and the files land in the real database."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from api.auth import rate_limit_http
from api.common import fetch as fetch_module
from api.common.abort import race_signal
from api.common.execution_budget import ExecutionBudgetExceeded, with_execution_deadline
from api.migration_providers import provider_retry
from api.tests.import_export.underlag_sweep import Underlag, counts, pdf
from api.tests.import_export.underlag_sweep import bare as bare
from api.tests.import_export.underlag_sweep import bucket_fixture as bucket_fixture

pytestmark = pytest.mark.asyncio

# Fortnox archive file ids are lowercase UUIDs.
FILE_A34 = "0b9f2c1e-7a3d-4c55-9f21-1a2b3c4d5e6f"
FILE_112 = "3f6d8a90-1b2c-4d3e-8f4a-5b6c7d8e9f01"
FILE_113 = "7c1e2d3f-4a5b-4c6d-9e7f-8a9b0c1d2e3f"
FILE_114 = "9d8c7b6a-5f4e-4d3c-8b2a-1f0e9d8c7b6a"
FILE_115 = "b1a2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5e"
FILE_130 = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"

YEARS_PATH = "/financialyears?page=1&limit=500"
VOUCHER_FILES_PATH = "/voucherfileconnections?financialyear=5&page=1&limit=500"
FILES_PATH = "/supplierinvoicefileconnections?page=1&limit=500"
INVOICES_PATH = "/supplierinvoices?page=1&limit=100"

type Answer = Callable[[dict[str, Any]], Awaitable[httpx.Response]]


def answer(status: int, content: bytes, content_type: str) -> Answer:
  async def respond(_init: dict[str, Any]) -> httpx.Response:
    return httpx.Response(status, content=content, headers={"Content-Type": content_type}, request=httpx.Request("GET", "https://api.fortnox.se"))

  return respond


def ok(payload: Any) -> Answer:
  return answer(200, json.dumps(payload).encode(), "application/json")


def file(content: str) -> Answer:
  return answer(200, pdf(content), "application/pdf")


def refusal(status: int, message: str, code: int) -> Answer:
  return answer(status, json.dumps({"ErrorInformation": {"error": 1, "message": message, "code": code}}).encode(), "application/json")


NO_PERMISSION = refusal(403, "Har inte behörighet för scope.", 2000663)


async def timed_out(_init: dict[str, Any]) -> httpx.Response:
  """Fortnox outlasting the client's 15 s per request."""
  raise TimeoutError("The operation was aborted due to timeout")


async def cut(_init: dict[str, Any]) -> httpx.Response:
  """Cut by the slice's hard stop, a moment before the slice's own clock reaches it."""
  raise ExecutionBudgetExceeded("underlag-continuation")


async def hangs(init: dict[str, Any]) -> httpx.Response:
  """Still answering when the caller gives up on it: only the abort ends it."""
  return await race_signal(asyncio.Event().wait(), init["signal"])  # type: ignore[return-value]


def listing(key: str, *items: dict[str, Any], pages: int = 1, page: int = 1) -> dict[str, Any]:
  return {"MetaInformation": {"@TotalResources": len(items), "@TotalPages": pages, "@CurrentPage": page}, key: list(items)}


def financial_years(method_2024: str = "ACCRUAL") -> dict[str, Any]:
  return listing(
    "FinancialYears",
    {"Id": 5, "FromDate": "2024-01-01", "ToDate": "2024-12-31", "AccountChartType": "BAS 2024", "AccountingMethod": method_2024},
    {"Id": 6, "FromDate": "2025-01-01", "ToDate": "2025-12-31", "AccountChartType": "BAS 2025", "AccountingMethod": "ACCRUAL"},
  )


def voucher_file(file_id: str, name: str, series: str, number: str) -> dict[str, Any]:
  return {"FileId": file_id, "Name": name, "VoucherDescription": "x", "VoucherNumber": number, "VoucherSeries": series, "VoucherYear": 5}


def invoice_file(file_id: str, name: str, number: str) -> dict[str, Any]:
  return {"FileId": file_id, "Name": name, "SupplierInvoiceNumber": number, "SupplierName": "Leverantören AB"}


def voucher(series: str, number: int, reference: str = "SUPPLIERINVOICE", year: int = 5) -> dict[str, Any]:
  return {"Number": number, "Series": series, "ReferenceType": reference, "Year": year}


def in_list(given_number: str, **extra: Any) -> dict[str, Any]:
  return {"GivenNumber": given_number, "Balance": "0", "Booked": True, "Cancel": False, "InvoiceDate": "2024-03-15", "Total": "1250", **extra}


def detail(given_number: str, **extra: Any) -> Answer:
  return ok({"SupplierInvoice": {"GivenNumber": given_number, "Booked": True, "Cancelled": False, **extra}})


A34 = voucher_file(FILE_A34, "kvitto-kontorsmaterial.pdf", "A", "34")
# The detail forms a slice asks when the register's list gave no index.
DETAIL_FORMS = {
  "/supplierinvoices/112": detail("112", VoucherSeries="D", VoucherNumber=17, VoucherYear=5),
  "/supplierinvoices/114": detail("114", Booked=False, VoucherSeries="D", VoucherNumber=0, VoucherYear=6),
  "/supplierinvoices/115": detail("115", Booked=False, Cancelled=True, VoucherSeries="D", VoucherNumber=0, VoucherYear=6),
}


class Fortnox:
  """Answers like api.fortnox.se/3 and keeps the requests; an unrouted one fails the read (418 is never retried)."""

  def __init__(self) -> None:
    self.requested: list[str] = []
    self.routes: dict[str, Answer] = {
      YEARS_PATH: ok(financial_years()),
      VOUCHER_FILES_PATH: ok(listing("VoucherFileConnections", A34)),
      "/voucherfileconnections?financialyear=6&page=1&limit=500": ok(listing("VoucherFileConnections")),
      # Two pages, as Fortnox pages any register past its limit.
      FILES_PATH: ok(
        listing(
          "SupplierInvoiceFileConnections",
          invoice_file(FILE_112, "faktura-2024-03.pdf", "112"),
          invoice_file(FILE_113, "faktura-2025-01.pdf", "113"),
          pages=2,
        )
      ),
      FILES_PATH.replace("page=1", "page=2"): ok(
        listing(
          "SupplierInvoiceFileConnections",
          invoice_file(FILE_114, "att-attestera.pdf", "114"),
          invoice_file(FILE_115, "makulerad.pdf", "115"),
          pages=2,
          page=2,
        )
      ),
      INVOICES_PATH: ok(
        listing(
          "SupplierInvoices",
          # The booking (D17) and the payment (E9): only the booking takes the file.
          in_list("112", Vouchers=[voucher("D", 17), voucher("E", 9, "SUPPLIERPAYMENT")]),
          # The list form names no voucher: the detail form must tell.
          in_list("113", InvoiceDate="2025-01-20"),
          in_list("114", Booked=False, Vouchers=[]),
          in_list("115", Cancel=True, Vouchers=[]),
        )
      ),
      "/supplierinvoices/113": detail("113", VoucherSeries="D", VoucherNumber=3, VoucherYear=6),
      f"/archive/{FILE_A34}": file("A34"),
      f"/archive/{FILE_112}": file("SI-112"),
      f"/archive/{FILE_113}": file("SI-113"),
    }

  async def fetch(self, url: str, init: dict[str, Any] | None = None) -> httpx.Response:
    path = str(url).removeprefix("https://api.fortnox.se/3")
    self.requested.append(path)
    return await self.routes.get(path, answer(418, f"unrouted {path}".encode(), "text/plain"))(init or {})


@pytest.fixture
def fortnox(monkeypatch: pytest.MonkeyPatch) -> Fortnox:
  fake = Fortnox()

  async def no_wait(*_args: Any) -> None:
    return None

  monkeypatch.setattr(fetch_module, "fetch", fake.fetch)
  monkeypatch.setattr(rate_limit_http, "get_redis", lambda: None)
  # The client waits between retries of a timeout or 5xx; the tests do not.
  monkeypatch.setattr(provider_retry, "wait_in_execution_budget", no_wait)
  return fake


type Books = dict[str, str]


async def migrated(kit: Underlag, *, reversed_copies: tuple[str, ...] = ()) -> Books:
  """Two years of migrated verifikat, by name; the named ones have a reversed first copy. D17 exists in both years: only
  Fortnox's financial year tells them apart."""
  await kit.connect("fortnox", "fortnox-token")
  await kit.period("2024-01-01", "2024-12-31")
  await kit.period("2025-01-01", "2025-12-31")
  entries: Books = {}
  for name, series, number, day in (
    ("a34", "A", 34, "2024-03-02"),
    ("d17-2024", "D", 17, "2024-03-15"),
    ("d17-2025", "D", 17, "2025-02-01"),
    ("d3-2025", "D", 3, "2025-01-20"),
  ):
    if name in reversed_copies:
      entries[f"{name}-first"] = await kit.verifikat(series, number, day)
      await kit.reverse(entries[f"{name}-first"], day)
    entries[name] = await kit.verifikat(series, number, day)
  return entries


def unreachable(scope: str, reason: str, message: str | None) -> dict[str, Any]:
  return {"source": "supplier_invoice_files", "scope": scope, "reason": reason, "providerMessage": message}


class TestSupplierInvoiceFiles:
  async def test_links_each_file_to_the_verifikat_that_booked_the_invoice(self, bare: Underlag, fortnox: Fortnox) -> None:
    books = await migrated(bare)
    result = await bare.sweep()
    # 114 (never booked) and 115 (cancelled) have no verifikat to sit on.
    assert counts(result, "provider", "total", "scanned", "linked", "skipped", "unmatched", "failed", "unreachableSources") == ("fortnox", 3, 3, 3, 0, 0, 0, [])
    # 112 is D17 of financial year 5 (2024), never the 2025 D17.
    assert bare.linked_to == [books["a34"], books["d17-2024"], books["d3-2025"]]
    name, metadata = bare.uploaded_names[1], bare.uploads[1][1]
    assert (name, metadata["idempotency_key"], metadata["extractionOwner"]) == ("faktura-2024-03.pdf", books["d17-2024"], "none")
    # The detail form is read only for the invoice whose list form named no booking.
    assert [path for path in fortnox.requested if path.startswith("/supplierinvoices/")] == ["/supplierinvoices/113"]
    assert not {f"/archive/{FILE_114}", f"/archive/{FILE_115}"} & set(fortnox.requested)

  async def test_previews_without_downloads_or_detail_reads(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    assert counts(await bare.sweep(dry_run=True), "dryRun", "total", "scanned", "linked", "unmatched", "failed") == (True, 3, 3, 2, 0, 0)
    assert not [path for path in fortnox.requested if path.startswith(("/archive/", "/supplierinvoices/"))]
    assert not bare.uploads

  async def test_a_re_run_skips_the_files_already_archived(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    await bare.sweep()
    assert counts(await bare.sweep(), "linked", "skipped", "failed") == (0, 3, 0)
    assert len(await bare.documents()) == 3

  async def test_leaves_a_verifikat_with_other_underlag_alone(self, bare: Underlag, fortnox: Fortnox) -> None:
    books = await migrated(bare)
    await bare.attach(books["d17-2024"], pdf("own scan"))
    assert counts(await bare.sweep(), "linked", "skipped", "failed") == (2, 1, 0)
    assert bare.linked_to == [books["a34"], books["d3-2025"]]
    assert f"/archive/{FILE_112}" not in fortnox.requested

  async def test_downloads_a_file_on_both_the_voucher_and_its_invoice_once(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    fortnox.routes[VOUCHER_FILES_PATH] = ok(listing("VoucherFileConnections", A34, voucher_file(FILE_112, "faktura-2024-03.pdf", "D", "17")))
    assert counts(await bare.sweep(), "total", "linked", "skipped") == (3, 3, 0)
    assert fortnox.requested.count(f"/archive/{FILE_112}") == 1

  async def test_links_to_the_live_verifikat_never_the_reversed_copy(self, bare: Underlag, fortnox: Fortnox) -> None:
    books = await migrated(bare, reversed_copies=("a34", "d17-2024"))
    assert counts(await bare.sweep(), "linked", "unmatched", "failed") == (3, 0, 0)
    assert bare.linked_to == [books["a34"], books["d17-2024"], books["d3-2025"]]

  async def test_leaves_a_file_unmatched_when_only_a_reversed_copy_carries_its_verifikat(self, bare: Underlag, fortnox: Fortnox) -> None:
    books = await migrated(bare)
    await bare.reverse(books["d17-2024"], "2024-03-15")
    result = await bare.sweep()
    assert counts(result, "linked", "unmatched") == (2, 1)
    assert result["unmatchedSamples"] == [{"uploadId": f"si:112:{FILE_112}", "voucher": "D17", "date": "2024-01-01", "reason": "only_reversed"}]
    assert f"/archive/{FILE_112}" not in fortnox.requested

  async def test_reports_a_locked_year_without_downloading(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    await bare.lock("2025-01-01")
    assert counts(await bare.sweep(), "linked", "locked", "failed", "lockedPeriods") == (2, 1, 0, ["2025"])
    assert f"/archive/{FILE_113}" not in fortnox.requested

  async def test_counts_an_invoice_whose_financial_year_is_not_listed_as_unmatched(self, bare: Underlag, fortnox: Fortnox) -> None:
    books = await migrated(bare)
    # 112 names year "2024", which is no financial-year id; 113's detail form names no voucher; 114 and 115 are missing
    # from this listing and their detail forms answer 404. None is a guess, none is a failure.
    fortnox.routes |= {
      INVOICES_PATH: ok(listing("SupplierInvoices", in_list("112", Vouchers=[voucher("D", 17, year=2024)]))),
      "/supplierinvoices/113": ok({"SupplierInvoice": {"GivenNumber": "113", "VoucherSeries": "D", "VoucherNumber": 0, "VoucherYear": 6}}),
      "/supplierinvoices/114": refusal(404, "Kan inte hitta leverantörsfakturan.", 2000434),
      "/supplierinvoices/115": answer(404, b"", "text/plain"),
    }
    result = await bare.sweep()
    assert counts(result, "linked", "failed", "unmatched") == (1, 0, 4)
    assert bare.linked_to == [books["a34"]]
    assert [sample["voucher"] for sample in result["unmatchedSamples"]] == [f"(supplier invoice {n})" for n in (112, 113, 114, 115)]


class TestCashMethod:
  """Kontantmetoden (crm#2112): Fortnox books the purchase when it is paid, so the payment (E9) takes the file."""

  PAYMENT = voucher("E", 9, "SUPPLIERPAYMENT")

  async def company(self, kit: Underlag, fortnox: Fortnox, *, method: str = "CASH", balance: float = 0) -> str:
    fortnox.routes |= {
      YEARS_PATH: ok(financial_years(method)),
      VOUCHER_FILES_PATH: ok(listing("VoucherFileConnections")),
      FILES_PATH: ok(listing("SupplierInvoiceFileConnections", invoice_file(FILE_130, "faktura-telefoni.pdf", "130"))),
      INVOICES_PATH: ok(listing("SupplierInvoices", in_list("130", Booked=False, Vouchers=[self.PAYMENT]))),
      "/supplierinvoices/130": detail("130", Booked=False, Balance=balance, Total=1250, Vouchers=[self.PAYMENT]),
      f"/archive/{FILE_130}": file("SI-130"),
    }
    await migrated(kit)
    return await kit.verifikat("E", 9, "2024-04-15")

  async def test_links_the_file_of_a_paid_invoice_to_the_payment_that_booked_it(self, bare: Underlag, fortnox: Fortnox) -> None:
    payment = await self.company(bare, fortnox)
    assert counts(await bare.sweep(), "total", "linked", "unmatched", "failed") == (1, 1, 0, 0)
    assert bare.linked_to == [payment]
    assert "/supplierinvoices/130" in fortnox.requested

  async def test_never_puts_it_on_the_payment_in_a_faktureringsmetod_year(self, bare: Underlag, fortnox: Fortnox) -> None:
    await self.company(bare, fortnox, method="ACCRUAL")
    assert counts(await bare.sweep(), "total", "linked", "unmatched", "failed") == (1, 0, 1, 0)
    assert f"/archive/{FILE_130}" not in fortnox.requested

  async def test_a_first_instalment_does_not_take_the_file(self, bare: Underlag, fortnox: Fortnox) -> None:
    await self.company(bare, fortnox, balance=500)
    assert counts(await bare.sweep(), "total", "linked", "unmatched") == (1, 0, 1)
    assert not bare.uploads

  async def test_links_through_the_detail_form_alone_when_the_list_times_out(self, bare: Underlag, fortnox: Fortnox) -> None:
    payment = await self.company(bare, fortnox)
    fortnox.routes[INVOICES_PATH] = timed_out
    assert counts(await bare.sweep(), "total", "linked", "unmatched") == (1, 1, 0)
    assert bare.linked_to == [payment]


class TestUnreachableRegisters:
  LICENCE = "Det finns ingen aktiv licens för önskat scope."

  @pytest.mark.parametrize(
    ("path", "refused", "reported"),
    [
      (FILES_PATH, NO_PERMISSION, unreachable("connectfile", "permission", "Har inte behörighet för scope.")),
      (INVOICES_PATH, refusal(403, LICENCE, 2001101), unreachable("supplierinvoice", "license", LICENCE)),
    ],
    ids=["file register refused", "invoice register without a licence"],
  )
  async def test_names_the_refused_scope_and_still_links_the_voucher_files(
    self, bare: Underlag, fortnox: Fortnox, path: str, refused: Answer, reported: dict[str, Any]
  ) -> None:
    books = await migrated(bare)
    fortnox.routes[path] = refused
    result = await bare.sweep()
    assert counts(result, "total", "linked", "failed") == (1, 1, 0)
    assert bare.linked_to == [books["a34"]]
    assert result["unreachableSources"] == [reported]

  async def test_a_failing_listing_is_an_error_that_keeps_the_run_open(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    fortnox.routes[FILES_PATH] = refusal(400, "Ogiltig parameter.", 2000588)
    result = await bare.sweep()
    assert result["unreachableSources"] == [unreachable("connectfile", "error", "Ogiltig parameter.")]
    # The files that source keeps were not listed: the next slice lists again after the last handled file (crm#1642).
    assert counts(result, "total", "linked", "partial", "nextCursor") == (1, 1, True, FILE_A34)

  async def test_a_later_slice_that_cannot_list_stays_open_without_moving(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    fortnox.routes[FILES_PATH] = timed_out
    result = await bare.sweep(cursor=FILE_A34)
    assert counts(result, "scanned", "linked", "partial", "nextCursor") == (0, 0, True, FILE_A34)
    assert [(entry["scope"], entry["reason"]) for entry in result["unreachableSources"]] == [("connectfile", "error")]

  async def test_a_refusal_still_ends_the_run(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    fortnox.routes[FILES_PATH] = NO_PERMISSION
    result = await bare.sweep(cursor=FILE_A34)
    assert counts(result, "scanned", "partial", "nextCursor") == (0, False, None)
    assert [(entry["scope"], entry["reason"]) for entry in result["unreachableSources"]] == [("connectfile", "permission")]

  async def test_previews_a_failing_listing_as_a_finished_look(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    fortnox.routes[FILES_PATH] = timed_out
    assert counts(await bare.sweep(dry_run=True), "dryRun", "total", "partial", "nextCursor") == (True, 1, False, None)

  async def test_links_every_file_through_its_detail_form_when_the_list_times_out(self, bare: Underlag, fortnox: Fortnox) -> None:
    books = await migrated(bare)
    fortnox.routes |= {INVOICES_PATH: timed_out, **DETAIL_FORMS}
    result = await bare.sweep()
    # Six attempts at the list, then each invoice is asked on its own.
    assert fortnox.requested.count(INVOICES_PATH) == 6
    # Without the list, 114 and 115 are counted as unmatched instead of being left out.
    assert counts(result, "total", "linked", "unmatched", "failed", "partial", "unreachableSources") == (5, 3, 2, 0, False, [])
    assert bare.linked_to == [books["a34"], books["d17-2024"], books["d3-2025"]]
    assert not {f"/archive/{FILE_114}", f"/archive/{FILE_115}"} & set(fortnox.requested)

  async def test_stops_refused_archive_downloads_without_failing_the_voucher_files(self, bare: Underlag, fortnox: Fortnox) -> None:
    books = await migrated(bare)
    fortnox.routes[f"/archive/{FILE_112}"] = NO_PERMISSION
    result = await bare.sweep()
    assert counts(result, "linked", "failed") == (1, 0)
    assert bare.linked_to == [books["a34"]]
    assert [(entry["scope"], entry["reason"]) for entry in result["unreachableSources"]] == [("archive", "permission")]
    # 113 sorts after 112 and is not tried once the scope was refused.
    assert not {"/supplierinvoices/113", f"/archive/{FILE_113}"} & set(fortnox.requested)


class TestSliceOutOfTime:
  """A slice whose time runs out in the supplier-invoice listing. Every slice lists Fortnox again before it sweeps, and on
  2026-11-22 one company's list outlasted the server's whole slice on most tries."""

  async def slice(self, kit: Underlag, hard_stop_ms: float, *, sweep_ms: float | None = None, **options: Any) -> dict[str, Any]:
    """One slice as the server runs it: swept to its deadline, cut at its hard stop."""
    now = time.time() * 1000
    if sweep_ms is not None:
      options |= {"time_budget_ms": sweep_ms, "sweep_deadline": now + sweep_ms}
    return await with_execution_deadline(now + hard_stop_ms, "underlag-continuation", lambda: kit.sweep(**options))

  async def test_ends_out_of_time_and_starts_no_file_when_the_hard_stop_lands_in_the_list(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    fortnox.routes[INVOICES_PATH] = hangs
    with pytest.raises(ExecutionBudgetExceeded):
      await self.slice(bare, 500)
    assert f"/archive/{FILE_A34}" not in fortnox.requested
    assert not bare.uploads

  async def test_a_cut_where_the_slice_ends_is_the_slice_running_out(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    fortnox.routes[INVOICES_PATH] = cut
    # The list's share reaches past the slice's end, so only the slice can have cut it.
    with pytest.raises(ExecutionBudgetExceeded):
      await self.slice(bare, 10_000)
    assert f"/archive/{FILE_A34}" not in fortnox.requested

  async def test_ends_out_of_time_past_the_voucher_files_instead_of_handing_its_cursor_back(self, bare: Underlag, fortnox: Fortnox) -> None:
    await migrated(bare)
    fortnox.routes[FILES_PATH] = hangs
    with pytest.raises(ExecutionBudgetExceeded):
      await self.slice(bare, 500, sweep_ms=400, cursor=FILE_A34)

  async def test_gives_up_on_a_list_that_outlasts_its_share_and_links_through_each_invoice(self, bare: Underlag, fortnox: Fortnox) -> None:
    books = await migrated(bare)
    fortnox.routes |= {INVOICES_PATH: hangs, **DETAIL_FORMS}
    result = await self.slice(bare, 20_000, sweep_ms=3_000)
    assert counts(result, "total", "linked", "unmatched", "failed", "partial", "unreachableSources") == (5, 3, 2, 0, False, [])
    assert bare.linked_to == [books["a34"], books["d17-2024"], books["d3-2025"]]
    assert "/supplierinvoices/112" in fortnox.requested
