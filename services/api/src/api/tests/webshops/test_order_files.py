"""Ports of the webshop order file tests: src/app/api/webshop-orders/__tests__/underlag.test.ts (12) and oss-underlag.test.ts (7),
kustom-settlement/__tests__/route.test.ts (9), and src/lib/webshop-orders/__tests__/ensure-order-underlag.test.ts (7).

The rows are real. The archive is a double where the TS mocked it (test_order_booking_lib renders the PDF, test_order_book_and_mark
archives it), and so is get_oss_underlag, whose rules webshops.api.08 tests."""

from datetime import date
from io import BytesIO
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.accounts import ops
from api.models.user import User
from api.tests.invoicing.conftest import upsert_settings
from api.tests.ledger.conftest import anonymous, insert_account, insert_entry, insert_period
from api.tests.salary.conftest import as_viewer, refuse
from api.tests.tenancy.conftest import make_company
from api.tests.webshops.conftest import insert
from api.tests.webshops.order_rows import insert_order
from api.webshop_orders import ensure_order_underlag, order_file_endpoints, order_underlag, oss_underlag
from api.webshop_orders.ensure_order_underlag import OrderUnderlagEnsured, OrderUnderlagRefused, ensure_webshop_order_underlag
from api.webshop_orders.order_underlag import ArchiveOrderUnderlagResult
from fastapi import FastAPI
from openpyxl import load_workbook
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


def refusal(response: httpx.Response, status: int, code: str) -> dict[str, Any]:
  assert (response.status_code, response.json()["error"]["code"]) == (status, code)
  return response.json()["error"].get("details") or {}


class Archive:
  """archive_webshop_order_underlag: files nothing, answers `answer` and records what it was asked."""

  def __init__(self) -> None:
    self.document_id = str(uuid4())
    self.answer = ArchiveOrderUnderlagResult(ok=True, document_id=self.document_id)
    self.calls: list[dict[str, Any]] = []

  async def __call__(self, _session: Any, **asked: Any) -> ArchiveOrderUnderlagResult:
    self.calls.append(asked)
    return self.answer


@pytest.fixture
def archive(monkeypatch: pytest.MonkeyPatch) -> Archive:
  double = Archive()
  monkeypatch.setattr(order_underlag, "archive_webshop_order_underlag", double)
  return double


@pytest_asyncio.fixture
async def entry(session: AsyncSession, company: UUID, user: User) -> UUID:
  period = await insert_period(session, company, user.id)
  for account in ("1930", "3001"):
    await insert_account(session, company, user.id, account)
  return (await insert_entry(session, company, user.id, period, (("1930", 500, 0), ("3001", 0, 500))))[0]


async def insert_document(session: AsyncSession, company: UUID, user: User, entry_id: UUID | None, **overrides: Any) -> UUID:
  """The system's orderunderlag on `entry_id`."""
  values: dict[str, Any] = {
    "company_id": company,
    "user_id": user.id,
    "file_name": "Orderunderlag_1001_2026-08-01.pdf",
    "mime_type": "application/pdf",
    "file_size_bytes": 5,
    "storage_path": f"documents/{uuid4()}.pdf",
    "sha256_hash": uuid4().hex * 2,
    "upload_source": "system",
    "journal_entry_id": entry_id,
    **overrides,
  }
  return await insert(session, "document_attachments", **values)


class TestEnsureOrderUnderlag:
  @staticmethod
  async def ensure(session: AsyncSession, company: UUID, user: User, order_id: Any) -> OrderUnderlagEnsured | OrderUnderlagRefused:
    return await ensure_webshop_order_underlag(session, company, user.id, str(order_id), get_logger("test"))

  async def test_reports_not_found_for_an_order_outside_the_company(self, session: AsyncSession, company: UUID, user: User, archive: Archive) -> None:
    order = await insert_order(session, await make_company(session, user, active=False), user)
    assert await self.ensure(session, company, user, order) == OrderUnderlagRefused("not_found")
    assert archive.calls == []

  async def test_reports_not_booked_when_the_order_has_no_verifikat(self, session: AsyncSession, company: UUID, user: User, archive: Archive) -> None:
    assert await self.ensure(session, company, user, await insert_order(session, company, user)) == OrderUnderlagRefused("not_booked")
    assert archive.calls == []

  @pytest.mark.parametrize("other", [{"upload_source": "file_upload"}, {"is_current_version": False}, {"file_name": "Kvitto.pdf"}, {"journal_entry_id": None}])
  async def test_looks_only_for_the_current_system_orderunderlag_on_that_verifikat(
    self, session: AsyncSession, company: UUID, user: User, archive: Archive, entry: UUID, other: dict[str, Any]
  ) -> None:
    order = await insert_order(session, company, user, journal_entry_id=entry)
    await insert_document(session, company, user, entry, **other)
    assert await self.ensure(session, company, user, order) == OrderUnderlagEnsured(str(entry), archive.document_id, already_attached=False)

  async def test_archives_when_the_verifikat_has_no_orderunderlag(
    self, session: AsyncSession, company: UUID, user: User, archive: Archive, entry: UUID
  ) -> None:
    order = await insert_order(session, company, user, journal_entry_id=entry)
    assert await self.ensure(session, company, user, order) == OrderUnderlagEnsured(str(entry), archive.document_id, already_attached=False)
    [asked] = archive.calls
    assert (asked["company_id"], asked["user_id"], asked["journal_entry_id"], str(asked["order"]["id"])) == (company, user.id, str(entry), str(order))

  async def test_never_files_a_second_copy(self, session: AsyncSession, company: UUID, user: User, archive: Archive, entry: UUID) -> None:
    order = await insert_order(session, company, user, journal_entry_id=entry)
    document = await insert_document(session, company, user, entry)
    assert await self.ensure(session, company, user, order) == OrderUnderlagEnsured(str(entry), str(document), already_attached=True)
    assert archive.calls == []

  async def test_fails_closed_when_the_lookup_errors_instead_of_archiving_blind(
    self, session: AsyncSession, company: UUID, user: User, archive: Archive, entry: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    order = await insert_order(session, company, user, journal_entry_id=entry)

    async def broken(session_: AsyncSession, statement: str, params: Any) -> Any:
      return await ops.attempt(session_, statement.replace("document_attachments", "no_such_table"), params)

    monkeypatch.setattr(ensure_order_underlag, "attempt", broken)
    with capture_logs() as logs:
      assert await self.ensure(session, company, user, order) == OrderUnderlagRefused("failed", str(entry))
    assert archive.calls == []
    assert [(log["event"], log["log_level"]) for log in logs] == [("order underlag lookup failed", "error")]

  async def test_reports_failed_when_the_archive_fails_again(self, session: AsyncSession, company: UUID, user: User, archive: Archive, entry: UUID) -> None:
    order = await insert_order(session, company, user, journal_entry_id=entry)
    archive.answer = ArchiveOrderUnderlagResult(ok=False, document_id=None)
    assert await self.ensure(session, company, user, order) == OrderUnderlagRefused("failed", str(entry))


class TestPreviewUnderlag:
  async def test_401_without_a_session(self, app: FastAPI, session: AsyncSession, company: UUID, user: User) -> None:
    order = await insert_order(session, company, user)
    assert (await anonymous(app, "GET", f"/webshop-orders/{order}/underlag")).status_code == 401

  async def test_404_when_the_company_has_no_such_order(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    others = await insert_order(session, await make_company(session, user, active=False), user)
    for order_id in (others, uuid4(), "order-1"):
      response = await client.get(f"/webshop-orders/{order_id}/underlag")
      refusal(response, 404, "WEBSHOP_ORDER_NOT_FOUND")
      assert response.headers["cache-control"] == "private, no-store"

  async def test_refuses_a_non_sek_order_without_a_sek_conversion_as_booking_does(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    order = await insert_order(session, company, user, currency="EUR", total_sek=None, exchange_rate=None)
    assert refusal(await client.get(f"/webshop-orders/{order}/underlag"), 422, "WEBSHOP_ORDER_FX_UNRESOLVED") == {"currency": "EUR"}

  async def test_renders_the_pdf_inline_without_storing_anything(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive
  ) -> None:
    response = await client.get(f"/webshop-orders/{await insert_order(session, company, user)}/underlag")
    assert response.status_code == 200
    assert response.content.startswith(b"%PDF-")
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "private, no-store"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith("inline;")
    assert "Orderunderlag_1001_2026-08-01.pdf" in disposition
    assert archive.calls == []
    assert await session.scalar(text("SELECT count(*) FROM document_attachments WHERE company_id = :c"), {"c": company}) == 0

  async def test_answers_a_structured_error_when_rendering_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def broken(*_args: Any) -> Any:
      raise RuntimeError("render broke")

    monkeypatch.setattr(order_underlag, "render_webshop_order_underlag_pdf", broken)
    refusal(await client.get(f"/webshop-orders/{await insert_order(session, company, user)}/underlag"), 500, "WEBSHOP_ORDER_UNDERLAG_FAILED")


class TestArchiveUnderlag:
  async def test_401_without_a_session(self, app: FastAPI, session: AsyncSession, company: UUID, user: User, archive: Archive) -> None:
    order = await insert_order(session, company, user)
    assert (await anonymous(app, "POST", f"/webshop-orders/{order}/underlag")).status_code == 401
    assert archive.calls == []

  async def test_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive, entry: UUID) -> None:
    order = await insert_order(session, company, user, journal_entry_id=entry)
    await as_viewer(session, company, user)
    assert (await client.post(f"/webshop-orders/{order}/underlag")).status_code == 403
    assert archive.calls == []

  @pytest.mark.usefixtures("company")
  async def test_404_when_the_company_has_no_such_order(self, client: httpx.AsyncClient) -> None:
    refusal(await client.post(f"/webshop-orders/{uuid4()}/underlag"), 404, "WEBSHOP_ORDER_NOT_FOUND")

  async def test_409_when_the_order_is_not_booked(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive) -> None:
    refusal(await client.post(f"/webshop-orders/{await insert_order(session, company, user)}/underlag"), 409, "WEBSHOP_ORDER_NOT_BOOKED")
    assert archive.calls == []

  async def test_archives_the_missing_orderunderlag_on_the_booked_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive, entry: UUID
  ) -> None:
    order = await insert_order(session, company, user, journal_entry_id=entry)
    response = await client.post(f"/webshop-orders/{order}/underlag")
    expected = {"journal_entry_id": str(entry), "document_id": archive.document_id, "already_attached": False}
    assert (response.status_code, response.json()) == (200, {"data": expected})
    [asked] = archive.calls
    assert (str(asked["company_id"]), str(asked["user_id"]), asked["journal_entry_id"]) == (str(company), str(user.id), str(entry))

  async def test_answers_already_attached_without_filing_a_second_copy(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive, entry: UUID
  ) -> None:
    order = await insert_order(session, company, user, journal_entry_id=entry)
    document = await insert_document(session, company, user, entry)
    response = await client.post(f"/webshop-orders/{order}/underlag")
    assert response.json() == {"data": {"journal_entry_id": str(entry), "document_id": str(document), "already_attached": True}}
    assert archive.calls == []

  async def test_answers_a_retryable_structured_error_when_the_archive_fails_again(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, archive: Archive, entry: UUID
  ) -> None:
    order = await insert_order(session, company, user, journal_entry_id=entry)
    archive.answer = ArchiveOrderUnderlagResult(ok=False, document_id=None)
    details = refusal(await client.post(f"/webshop-orders/{order}/underlag"), 500, "WEBSHOP_ORDER_UNDERLAG_FAILED")
    assert details == {"journal_entry_id": str(entry)}


KUSTOM = "/webshop-orders/kustom-settlement"
REPORT = "\n".join(
  [
    "total_sale_amount;total_fee_amount;total_return_amount;total_settlement_amount;total_tax_amount;payment_reference;settlement_currency;payout_date;merchant_id",
    "1250.00;12.50;300.00;934.37;3.13;PAY123;SEK;2026-11-19T00:00:00.000Z;M100",
    "type;capture_date;sale_date;order_id;short_order_id;capture_id;merchant_reference1;amount;posting_currency;refund_id;purchase_country;tax_rate_1;tax_amount_1",
    "SALE;2026-11-18T09:00:00.000Z;2026-11-17T20:00:00.000Z;order-a;AAAA-1;cap-1;REFA;1250.00;SEK;;SE;2500;250.00",
    "FEE;2026-11-18T09:00:00.000Z;2026-11-17T20:00:00.000Z;order-a;AAAA-1;cap-1;REFA;12.50;SEK;;SE;;",
    "RETURN;2026-11-18T07:00:00.000Z;2026-10-02T10:00:00.000Z;order-c;CCCC;;REFC;300.00;SEK;ref-1;SE;2500;60.00",
  ]
)


def upload(content: str) -> dict[str, Any]:
  return {"files": {"file": ("Settlement_Report_PAY123.csv", content.encode(), "text/csv")}}


class TestKustomSettlement:
  @staticmethod
  async def stored(session: AsyncSession, company: UUID) -> list[tuple[Any, ...]]:
    rows = await session.execute(
      text("""SELECT order_number, row_type, total::float, paid_date, is_paid, status FROM webshop_orders
               WHERE company_id = :c AND platform = 'kustom' ORDER BY order_number"""),
      {"c": company},
    )
    return [tuple(found) for found in rows]

  async def test_401_without_a_session(self, app: FastAPI, session: AsyncSession, company: UUID) -> None:
    assert (await anonymous(app, "POST", KUSTOM, **upload(REPORT))).status_code == 401
    assert await self.stored(session, company) == []

  async def test_refuses_a_member_who_may_not_write(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await as_viewer(session, company, user)
    assert (await client.post(KUSTOM, **upload(REPORT))).status_code == 403
    assert await self.stored(session, company) == []

  @pytest.mark.usefixtures("company")
  async def test_400_when_no_file_is_attached(self, client: httpx.AsyncClient) -> None:
    for form in ({"files": {"other": ("a.csv", b"a", "text/csv")}}, {"data": {"file": "text"}}):
      refusal(await client.post(KUSTOM, **form), 400, "KUSTOM_SETTLEMENT_NO_FILE")

  @pytest.mark.usefixtures("company")
  async def test_refuses_a_file_above_ten_megabytes(self, client: httpx.AsyncClient) -> None:
    response = await client.post(KUSTOM, **upload("x" * (10 * 1024 * 1024 + 1)))
    assert response.json()["error"]["code"] == "KUSTOM_SETTLEMENT_TOO_LARGE"

  async def test_400_for_a_file_that_is_not_a_kustom_settlement_report(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    response = await client.post(KUSTOM, **upload("Datum;Text;Belopp\n2026-11-18;Insättning;100,00"))
    refusal(response, 400, "KUSTOM_SETTLEMENT_NOT_RECOGNIZED")
    assert await self.stored(session, company) == []

  async def test_400_when_the_report_has_no_consumer_vat(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    response = await client.post(KUSTOM, **upload(REPORT.replace(";tax_rate_1;tax_amount_1", "")))
    refusal(response, 400, "KUSTOM_SETTLEMENT_NO_CONSUMER_VAT")
    assert await self.stored(session, company) == []

  async def test_writes_the_sales_and_returns_and_answers_with_the_payout(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Another company's shop feed says nothing about this one's orders.
    await insert_order(session, await make_company(session, user, active=False), user, order_number="REFA")
    answers = [await client.post(KUSTOM, **upload(REPORT)) for _ in range(2)]
    assert [response.status_code for response in answers] == [200, 200]
    assert await self.stored(session, company) == [
      ("REFA", "order", 1250, date(2026, 11, 18), True, "paid"),
      ("REFC", "refund", -300, date(2026, 11, 18), True, "refund"),
    ]
    expected = {
      "payout": {
        "reference": "PAY123",
        "merchantId": "M100",
        "payoutDate": "2026-11-19",
        "currency": "SEK",
        "sales": 1250,
        "returns": 300,
        "reversals": 0,
        "fees": 12.5,
        "feeVat": 3.13,
        "holdback": 0,
        "release": 0,
        "other": 0,
        "settlement": 934.37,
      },
      "sales": 1,
      "refunds": 1,
      "inserted": 2,
      "updated": 0,
      "unchanged": 0,
      "frozen_flagged": 0,
      "sales_held": 0,
      "returns_held": 0,
      "returns_left_out": {"count": 0, "total": 0},
    }
    assert answers[0].json()["data"] == expected
    # The same file read twice changes nothing.
    assert answers[1].json()["data"] == {**expected, "inserted": 0, "unchanged": 2}

  @pytest.mark.parametrize("platform", ["woocommerce", "shopify"])
  async def test_holds_a_sale_the_shop_feed_already_has_and_leaves_its_return_out(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, platform: str
  ) -> None:
    for number in ("REFA", "REFC"):
      await insert_order(session, company, user, platform=platform, order_number=number, platform_order_id=number)
    data = (await client.post(KUSTOM, **upload(REPORT))).json()["data"]
    assert [(stored[0], *stored[4:]) for stored in await self.stored(session, company)] == [("REFA", False, "needs_review")]
    assert (data["sales_held"], data["returns_left_out"]) == (1, {"count": 1, "total": 300})

  async def test_500_and_writes_nothing_when_the_shop_feeds_cannot_be_asked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def broken(session_: AsyncSession, statement: str, params: Any) -> Any:
      return await ops.attempt(session_, statement.replace("webshop_orders", "no_such_table"), params)

    monkeypatch.setattr(order_file_endpoints, "attempt", broken)
    refusal(await client.post(KUSTOM, **upload(REPORT)), 500, "KUSTOM_SETTLEMENT_IMPORT_FAILED")
    assert await self.stored(session, company) == []

  @pytest.mark.usefixtures("company")
  async def test_500_when_rows_could_not_be_saved(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    await refuse(session, "webshop_orders")
    refusal(await client.post(KUSTOM, **upload(REPORT)), 500, "KUSTOM_SETTLEMENT_IMPORT_FAILED")


OSS = "/webshop-orders/oss-underlag"
UNDERLAG: dict[str, Any] = {
  "period": {"year": 2026, "quarter": 3, "start": "2026-07-01", "end": "2026-09-30", "label": "Q3 2026", "deadline": "2026-10-31"},
  "rows": [
    {
      "country": "DE",
      "vat_rate": 19,
      "net_eur": 88.25,
      "vat_eur": 16.77,
      "net_sek": 1000,
      "vat_sek": 190,
      "order_count": 1,
      "voucher_count": 1,
      "rate_mismatch": True,
    }
  ],
  "corrections": [
    {"country": "DE", "period": {"year": 2026, "quarter": 2, "label": "Q2 2026"}, "vat_eur": -3.49, "vat_sek": -38, "refund_count": 1, "voucher_count": 0}
  ],
  "totals": {"net_eur": 88.25, "vat_eur": 16.77, "corrections_vat_eur": -3.49, "net_sek": 1000, "vat_sek": 190, "corrections_vat_sek": -38},
  "rates": [{"currency": "SEK", "for_date": "2026-09-30", "rate": 11.331, "rate_date": "2026-09-30", "unavailable": False}],
  "ledger_vat_sek": 152,
  "unaccounted": [],
  "refund_vouchers": [
    {
      "journal_entry_id": "e2",
      "voucher_series": "A",
      "voucher_number": 2,
      "entry_date": "2026-08-15",
      "description": "Kreditfaktura",
      "net_sek": -400,
      "vat_sek": -76,
    }
  ],
  "accounts": [],
  "warnings": [],
  "nil_return": False,
}


class Underlag:
  def __init__(self) -> None:
    self.answer: dict[str, Any] = {"ok": True, "data": UNDERLAG}
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, _session: Any, company_id: Any, user_id: Any, query: Any, *, log: Any) -> dict[str, Any]:
    assert log is not None
    self.calls.append((str(company_id), str(user_id), query))
    return self.answer


@pytest.fixture
def underlag(monkeypatch: pytest.MonkeyPatch) -> Underlag:
  double = Underlag()
  monkeypatch.setattr(oss_underlag, "get_oss_underlag", double)
  return double


@pytest.mark.usefixtures("company")
class TestOssUnderlag:
  @pytest.mark.parametrize("url", [OSS, f"{OSS}/xlsx"])
  async def test_401_without_a_session(self, app: FastAPI, underlag: Underlag, url: str) -> None:
    assert (await anonymous(app, "GET", f"{url}?year=2026&quarter=3")).status_code == 401
    assert underlag.calls == []

  @pytest.mark.parametrize("url", [OSS, f"{OSS}/xlsx"])
  @pytest.mark.parametrize("query", ["year=2026&quarter=5", "year=2026&quarter=0", "year=2020&quarter=1", "quarter=3"])
  async def test_400_for_a_quarter_that_is_not_1_to_4_or_a_year_before_the_scheme(
    self, client: httpx.AsyncClient, underlag: Underlag, url: str, query: str
  ) -> None:
    assert (await client.get(f"{url}?{query}")).status_code == 400
    assert underlag.calls == []

  async def test_answers_the_underlag_for_the_company_and_quarter(self, client: httpx.AsyncClient, underlag: Underlag, company: UUID, user: User) -> None:
    response = await client.get(f"{OSS}?year=2026&quarter=3")
    assert (response.status_code, response.json()) == (200, {"data": UNDERLAG})
    assert underlag.calls == [(str(company), str(user.id), {"year": 2026, "quarter": 3})]

  @pytest.mark.parametrize("url", [OSS, f"{OSS}/xlsx"])
  async def test_answers_the_structured_error_when_the_underlag_cannot_be_built(self, client: httpx.AsyncClient, underlag: Underlag, url: str) -> None:
    underlag.answer = {"ok": False, "code": "OSS_UNDERLAG_FAILED", "details": {"reason": "timeout"}}
    refusal(await client.get(f"{url}?year=2026&quarter=3"), 500, "OSS_UNDERLAG_FAILED")

  async def test_streams_the_workbook_named_after_the_company_and_the_quarter(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, underlag: Underlag
  ) -> None:
    whole = {**UNDERLAG["rows"][0], "country": "FI", "rate_mismatch": False}
    underlag.answer = {"ok": True, "data": {**UNDERLAG, "rows": [*UNDERLAG["rows"], whole]}}
    await upsert_settings(session, company, user.id, company_name="Testbolaget AB")
    response = await client.get(f"{OSS}/xlsx?year=2026&quarter=3")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert 'filename="oss-underlag-testbolaget-ab-20260930.xlsx"' in response.headers["content-disposition"]
    workbook = load_workbook(BytesIO(response.content))
    assert workbook.sheetnames == ["OSS Q3 2026", "Rättelser", "Ej i underlaget", "Avräknade återbetalningar", "ECB-kurser"]
    cells = {sheet.title: [[cell.value for cell in line] for line in sheet.iter_rows(min_row=2)] for sheet in workbook}
    assert cells["OSS Q3 2026"] == [
      ["DE", 19, 88.25, 16.77, 1000, 190, 1, 1, "Momsen stämmer inte med momssatsen"],
      ["FI", 19, 88.25, 16.77, 1000, 190, 1, 1, None],
    ]
    assert cells["Rättelser"] == [["DE", "Q2 2026", -3.49, -38, 1, 0]]
    assert cells["Ej i underlaget"] == []
    [[voucher, booked_on, *rest]] = cells["Avräknade återbetalningar"]
    assert (voucher, booked_on.date(), rest) == ("A2", date(2026, 8, 15), ["Kreditfaktura", -400, -76])
    [[currency, for_date, rate, published]] = cells["ECB-kurser"]
    assert (currency, for_date.date(), rate, published.date()) == ("SEK", date(2026, 9, 30), "11.331", date(2026, 9, 30))
