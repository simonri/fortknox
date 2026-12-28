"""Ports of src/app/api/reports/{behandlingshistorik,bokslutsbilagor,full-archive}/__tests__/route.test.ts. The generators the TS
mocked are faked where they are still stubs (behandlingshistorik, the archive, the bokslut checklist)."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
import structlog
from api.closing import service as closing
from api.common.file_response import StreamedBodyHooks, streamed_body
from api.reports import archive_endpoints, behandlingshistorik, behandlingshistorik_pdf, bokslutsbilagor, full_archive_export
from api.reports.behandlingshistorik import ReportFile, format_stockholm_timestamp
from api.reports.behandlingshistorik_types import BEHANDLINGSHISTORIK_CATEGORIES
from api.reports.repository import ReportRepository
from api.tests.reports.conftest import Books, pdf_text
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

HISTORY = "/reports/behandlingshistorik"
BILAGOR = "/reports/bokslutsbilagor"
ARCHIVE = "/reports/full-archive"
NO_STORE = "private, no-store"
GIB = 1024**3


def replaced(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, **kwargs: Any) -> AsyncMock:
  mock = AsyncMock(**kwargs)
  monkeypatch.setattr(module, name, mock)
  return mock


class TestBehandlingshistorik:
  REPORT = {
    "company": {"name": "Testbolaget AB", "org_number": "556000-0001"},
    "period": {"id": "period-1", "name": "RÅ 2026", "start": "2026-01-01", "end": "2026-12-31"},
    "range": {"from": "2026-01-01", "to": "2026-12-31"},
    "mode": "fiscal_year",
    "total_events": 1,
    "generated_at": "2026-08-21T12:00:00.000Z",
    "app_version": "abc123",
    "by_category": {**dict.fromkeys(BEHANDLINGSHISTORIK_CATEGORIES, 0), "verifikation": 1},
    "events": [
      {
        "id": "entry:1",
        "occurred_at": "2026-03-10T09:30:00.000Z",
        "category": "verifikation",
        "event": "Verifikation bokförd",
        "object": "A12",
        "actor": {"type": "user", "user_id": "user-1", "label": "anna@example.se"},
        "details": [],
      }
    ],
  }

  @pytest.fixture
  def generate(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    return replaced(monkeypatch, behandlingshistorik, "generate_behandlingshistorik", return_value=self.REPORT)

  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, generate: AsyncMock) -> None:
    assert (await anonymous.get(HISTORY, params={"period_id": "period-1"})).status_code == 401
    generate.assert_not_awaited()

  @pytest.mark.parametrize("query", [{}, {"period_id": "period-1", "format": "docx"}])
  async def test_answers_400_without_a_period_id_and_on_an_unknown_format(
    self, client: httpx.AsyncClient, books: Books, generate: AsyncMock, query: dict[str, str]
  ) -> None:
    assert (await client.get(HISTORY, params=query)).status_code == 400
    generate.assert_not_awaited()

  async def test_answers_404_when_the_period_is_not_the_companys(self, client: httpx.AsyncClient, books: Books, generate: AsyncMock) -> None:
    generate.return_value = None
    res = await client.get(HISTORY, params={"period_id": "nope"})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "FISCAL_PERIOD_NOT_FOUND")

  async def test_answers_400_when_the_sub_range_falls_outside_the_period(self, client: httpx.AsyncClient, books: Books, generate: AsyncMock) -> None:
    res = await client.get(HISTORY, params={"period_id": str(books.period_id), "from_date": "2025-06-01", "to_date": "2026-02-01"})
    assert res.status_code == 400
    generate.assert_not_awaited()

  async def test_answers_404_for_a_sub_range_on_an_unknown_period(self, client: httpx.AsyncClient, books: Books, generate: AsyncMock) -> None:
    assert (await client.get(HISTORY, params={"period_id": str(uuid4()), "from_date": "2026-02-01"})).status_code == 404
    generate.assert_not_awaited()

  async def test_returns_the_report_as_json(self, client: httpx.AsyncClient, books: Books, generate: AsyncMock) -> None:
    res = await client.get(HISTORY, params={"period_id": "period-1", "category": "verifikation"})
    assert res.status_code == 200
    assert res.headers["cache-control"] == NO_STORE
    assert (res.json()["data"]["total_events"], res.json()["data"]["events"][0]["object"]) == (1, "A12")
    [call] = generate.await_args_list
    assert call.args[1] == books.company_id
    assert call.kwargs == {"period_id": "period-1", "from_date": None, "to_date": None, "categories": ["verifikation"], "app_version": None}

  async def test_actor_labels_are_the_profile_or_the_name_kept_for_this_company(self, books: Books) -> None:
    gone, elsewhere = str(uuid4()), str(uuid4())
    for company, user, email in ((books.company_id, gone, "bo@example.se"), (uuid4(), elsewhere, "eva@example.se")):
      await books.insert("rattelse_actor_names", company_id=company, user_id=user, email=email, full_name="Bo Berg", retention_expires_at="2033-12-31")
    await books.session.execute(text("DELETE FROM profiles WHERE id = :u"), {"u": books.user_id})
    await books.insert("profiles", id=str(books.user_id), email="", full_name="Anna Berg")
    labels = await behandlingshistorik.resolve_user_labels_from_profiles(books.session, [str(books.user_id), gone, elsewhere], books.company_id)
    assert labels == {str(books.user_id): "Anna Berg", gone: "bo@example.se"}

  async def test_passes_a_validated_sub_range_through(self, client: httpx.AsyncClient, books: Books, generate: AsyncMock) -> None:
    query = {"period_id": str(books.period_id), "from_date": "2026-03-01", "to_date": "2026-03-31"}
    assert (await client.get(HISTORY, params=query)).status_code == 200
    assert {k: v for k, v in generate.await_args_list[0].kwargs.items() if k in query} == query

  async def test_streams_csv_with_an_attachment_filename(
    self, client: httpx.AsyncClient, books: Books, generate: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    name = "behandlingshistorik-testbolaget-ab-20261231.csv"
    file = ReportFile("\ufeffTidpunkt,Kategori\n".encode(), "text/csv; charset=utf-8", name)
    export = replaced(monkeypatch, behandlingshistorik, "build_behandlingshistorik_export", return_value=file)
    res = await client.get(HISTORY, params={"period_id": "period-1", "format": "csv"})
    assert (res.status_code, res.headers["content-type"]) == (200, "text/csv; charset=utf-8")
    assert res.headers["content-disposition"].startswith("attachment") and name in res.headers["content-disposition"]
    export.assert_awaited_once_with(self.REPORT, "csv")
    assert "Tidpunkt,Kategori" in res.text

  async def test_a_generator_failure_is_the_report_error_without_its_message(self, client: httpx.AsyncClient, books: Books, generate: AsyncMock) -> None:
    generate.side_effect = RuntimeError("relation audit_log does not exist")
    res = await client.get(HISTORY, params={"period_id": "period-1"})
    assert (res.status_code, res.json()["error"]["code"]) == (500, "REPORT_GENERATION_FAILED")
    assert "audit_log" not in res.text

  @pytest.mark.parametrize(("mode", "day"), [("fiscal_year", "20261231"), ("date_range", "20260331")])
  async def test_streams_the_pdf_of_the_report(self, client: httpx.AsyncClient, books: Books, generate: AsyncMock, mode: str, day: str) -> None:
    generate.return_value = {**self.REPORT, "mode": mode, "range": {"from": "2026-03-01", "to": "2026-03-31"}}
    res = await client.get(HISTORY, params={"period_id": "period-1", "format": "pdf"})
    assert (res.status_code, res.headers["content-type"], res.headers["cache-control"]) == (200, "application/pdf", NO_STORE)
    assert f"behandlingshistorik-testbolaget-ab-{day}.pdf" in res.headers["content-disposition"]
    assert res.content.startswith(b"%PDF-")
    text = pdf_text(res)
    assert "anna@example.se" in text
    assert ("Urval: 2026-03-01 till 2026-03-31" in text) == (mode == "date_range")

  async def test_refuses_the_pdf_with_413_past_the_render_limit(
    self, client: httpx.AsyncClient, books: Books, generate: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    render = replaced(monkeypatch, behandlingshistorik_pdf, "render_behandlingshistorik_pdf", return_value=b"%PDF")
    generate.return_value = {**self.REPORT, "total_events": archive_endpoints.PDF_EVENT_LIMIT + 1}
    res = await client.get(HISTORY, params={"period_id": "period-1", "format": "pdf"})
    assert (res.status_code, res.json()["error"]["code"]) == (413, "REPORT_PDF_TOO_LARGE")
    render.assert_not_awaited()
    generate.return_value = {**self.REPORT, "total_events": archive_endpoints.PDF_EVENT_LIMIT}
    assert (await client.get(HISTORY, params={"period_id": "period-1", "format": "pdf"})).status_code == 200


class TestBokslutsbilagor:
  CHECKLIST = {
    "items": [
      {
        "key": "bank",
        "group": "avstamning",
        "label_sv": "Stäm av banken",
        "label_en": "Reconcile the bank",
        "effective_state": "done",
        "done_at": "2027-01-10T09:00:00+00:00",
        "done_by": None,
        "note": "Klar",
      }
    ],
    "summary": {"total": 1, "done": 1, "not_applicable": 0, "open": 0},
  }

  @pytest.fixture
  def checklist(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    return replaced(monkeypatch, closing, "build_bokslut_checklist", return_value=self.CHECKLIST)

  @pytest.fixture
  def generate(self, monkeypatch: pytest.MonkeyPatch, checklist: AsyncMock) -> AsyncMock:
    return replaced(monkeypatch, bokslutsbilagor, "generate_bokslutsbilagor", wraps=bokslutsbilagor.generate_bokslutsbilagor)

  async def test_401_without_a_session(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get(BILAGOR, params={"period_id": str(uuid4())})).status_code == 401

  async def test_400s_a_missing_or_malformed_period_id_and_an_unknown_format(self, client: httpx.AsyncClient, books: Books, generate: AsyncMock) -> None:
    for query in ({}, {"period_id": "nope"}, {"period_id": str(books.period_id), "format": "xlsx"}):
      assert (await client.get(BILAGOR, params=query)).status_code == 400
    generate.assert_not_awaited()

  async def test_returns_the_json_report_for_the_user_private_and_uncached(
    self, client: httpx.AsyncClient, books: Books, generate: AsyncMock, checklist: AsyncMock, ledger_leases: list[str]
  ) -> None:
    await signed_books(books)
    res = await client.get(BILAGOR, params={"period_id": str(books.period_id)})
    assert (res.status_code, res.headers["cache-control"]) == (200, NO_STORE)
    data = res.json()["data"]
    assert (data["company"], data["period"]["id"]) == ({"name": "Testbolaget AB", "org_number": data["company"]["org_number"]}, str(books.period_id))
    accounts = {a["account_number"]: a for a in data["accounts"]}
    loan = accounts["2350"]
    assert (loan["kind"], loan["opening_balance"], loan["movement"], loan["closing_balance"]) == ("manual", 0, -10_000, -10_000)
    assert (loan["external_balance"], loan["difference"]) == (-9_500, -500)
    assert loan["external_label_sv"] == "Saldo enligt underlag (angivet vid signering)"
    assert (loan["signoff"]["on_balansdag"], loan["signoff"]["signed_by_label"]) == (True, "anna@example.se")
    assert [(a["file_name"], a["uploaded_by_label"], a["removed_reason"]) for a in loan["attachments"]] == [
      ("lan.pdf", "anna@example.se", None),
      ("fel.pdf", "anna@example.se", "Fel fil"),
    ]
    other = accounts["1385"]
    assert (other["signoff"]["on_balansdag"], other["external_balance"], other["difference"]) == (False, None, None)
    assert data["summary"] == {"accounts": len(accounts), "signed_on_balansdag": 1, "signed_other_date": 1, "unsigned": len(accounts) - 2, "attachments": 1}
    assert data["checklist"]["items"][0] == {
      "key": "bank",
      "group": "avstamning",
      "label_sv": "Stäm av banken",
      "label_en": "Reconcile the bank",
      "state": "done",
      "done_at": "2027-01-10T09:00:00+00:00",
      "done_by_label": None,
      "note": "Klar",
    }
    assert generate.await_args_list[0].kwargs["user_id"] == books.user_id
    assert "readiness" not in checklist.await_args_list[0].kwargs
    assert ledger_leases == ["report_export"]

  async def test_without_a_user_the_checklist_skips_the_readiness(self, books: Books, checklist: AsyncMock) -> None:
    report = await bokslutsbilagor.generate_bokslutsbilagor(books.session, books.company_id, str(books.period_id))
    assert report is not None and report["accounts"] == []
    [call] = checklist.await_args_list
    assert await call.kwargs["accounts"] == []
    assert call.kwargs["readiness"] is None

  async def test_renders_the_pdf_with_a_dated_filename(self, client: httpx.AsyncClient, books: Books, checklist: AsyncMock) -> None:
    await signed_books(books)
    res = await client.get(BILAGOR, params={"period_id": str(books.period_id), "format": "pdf"})
    assert (res.status_code, res.headers["content-type"], res.headers["cache-control"]) == (200, "application/pdf", NO_STORE)
    assert "bokslutsbilagor-testbolaget-ab-20261231.pdf" in res.headers["content-disposition"]
    printed = pdf_text(res)
    for expected in (
      *("Balansdag 2026-12-31", "1 klara, 0 ej tillämpliga, 0 öppna av 1.", "[x] Klart Stäm av banken (Klar) 2027-01-10 10:00:00"),
      *("2350 Banklån", "-10 000,00", "Signerad per 2026-12-31 av anna@example.se (2027-01-05 13:00:00): Enligt saldobesked"),
      *("Senast signerad t.o.m. 2026-06-30 av anna@example.se", ", inte per balansdagen 2026-12-31", "lan.pdf", "sha256 aaaaaaaaaaaaaaaa"),
      *("Borttagen: fel.pdf (Fel fil)", "okänd"),
    ):
      assert expected in printed, printed

  async def test_404s_an_unknown_period_and_500s_a_failure_without_leaking_the_message(
    self, client: httpx.AsyncClient, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    unknown = await client.get(BILAGOR, params={"period_id": str(uuid4())})
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "FISCAL_PERIOD_NOT_FOUND")
    replaced(monkeypatch, bokslutsbilagor, "generate_bokslutsbilagor", side_effect=RuntimeError("relation account_reconciliations does not exist"))
    failed = await client.get(BILAGOR, params={"period_id": str(books.period_id)})
    assert (failed.status_code, failed.json()["error"]["code"]) == (500, "REPORT_GENERATION_FAILED")
    assert "relation" not in failed.text


async def signed_books(books: Books) -> None:
  """A loan signed on the balansdag 500 off its statement, with one file and one removed; a claim signed mid-year."""
  await books.session.execute(text("DELETE FROM profiles WHERE id = :u"), {"u": books.user_id})
  await books.insert("profiles", id=str(books.user_id), email="anna@example.se", full_name="Anna Berg")
  await books.accounts(k2350="Banklån", k1385="Fordran")
  await books.verifikat("2026-03-01", ("1385", 10_000, 0), ("2350", 0, 10_000))
  signed = {"signed_by": books.user_id, "signed_at": "2027-01-05T12:00:00+00:00"}
  await books.insert(
    "account_reconciliations",
    account_key="manual:2350",
    through_date="2026-12-31",
    external_balance=-9_500,
    ledger_balance=-10_000,
    **{"unexplained_difference": -500, "note": "Enligt saldobesked", **signed},
  )
  await books.insert(
    "account_reconciliations", **{"account_key": "manual:1385", "through_date": "2026-06-30", "external_balance": 1, "ledger_balance": 1, **signed}
  )
  for name, at, removed in (
    ("lan.pdf", "2027-01-05T10:00:00+00:00", {}),
    ("fel.pdf", "2027-01-05T11:00:00+00:00", {"removed_at": "2027-01-05T11:30:00+00:00", "removed_by": books.user_id, "removed_reason": "Fel fil"}),
  ):
    await books.insert(
      "account_reconciliation_attachments",
      account_key="manual:2350",
      through_date="2026-12-31",
      file_name=name,
      mime_type="application/pdf",
      size_bytes=5,
      **{"storage_bucket": "documents", "storage_path": f"x/{name}", "sha256": "a" * 64, "uploaded_by": books.user_id, "uploaded_at": at, **removed},
    )


async def chunks(*parts: bytes) -> AsyncIterator[bytes]:
  for part in parts:
    yield part


class TestFullArchive:
  @pytest.fixture
  def stream(self, monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock(side_effect=lambda *_a, **_k: chunks(b"PK"))
    monkeypatch.setattr(full_archive_export, "stream_full_archive", mock)
    return mock

  @pytest.fixture
  def estimate(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    size = full_archive_export.ArchiveSizeEstimate(total_bytes=10_000_000, document_bytes=5_000_000, document_count=7)
    return replaced(monkeypatch, full_archive_export, "estimate_archive_size", return_value=size)

  async def test_answers_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, stream: Mock) -> None:
    assert (await anonymous.get(ARCHIVE)).status_code == 401
    stream.assert_not_called()

  async def test_answers_403_for_a_member_without_archive_audit_access(
    self, client: httpx.AsyncClient, books: Books, stream: Mock, estimate: AsyncMock
  ) -> None:
    await books.role("member")
    with structlog.testing.capture_logs() as logged:
      res = await client.get(ARCHIVE)
    assert (res.status_code, res.json()["error"]["code"], res.headers["cache-control"]) == (403, "FORBIDDEN", NO_STORE)
    assert res.json()["error"]["details"] == {"required_roles": ["owner", "admin"]}
    [denied] = [line for line in logged if line["event"] == "full archive access denied"]
    assert (denied["log_level"], denied["role"], denied["companyId"]) == ("warning", "member", str(books.company_id))
    stream.assert_not_called()
    estimate.assert_not_awaited()

  async def test_rejects_when_the_role_read_again_finds_no_membership(
    self, client: httpx.AsyncClient, books: Books, stream: Mock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replaced(monkeypatch, ReportRepository, "member_role", return_value=None)
    assert (await client.get(ARCHIVE)).status_code == 403
    stream.assert_not_called()

  async def test_answers_500_when_the_membership_cannot_be_read(
    self, client: httpx.AsyncClient, books: Books, stream: Mock, estimate: AsyncMock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replaced(monkeypatch, ReportRepository, "member_role", side_effect=RuntimeError("database unavailable"))
    res = await client.get(ARCHIVE)
    assert (res.status_code, res.json()["error"]["code"]) == (500, "INTERNAL_ERROR")
    stream.assert_not_called()
    estimate.assert_not_awaited()

  async def test_returns_the_size_estimate_alone(self, client: httpx.AsyncClient, books: Books, stream: Mock, estimate: AsyncMock) -> None:
    await books.role("admin")
    res = await client.get(ARCHIVE, params={"estimate": "1", "scope": "all"})
    assert (res.status_code, res.headers["cache-control"]) == (200, NO_STORE)
    assert res.json()["data"] == {"total_bytes": 10_000_000, "document_bytes": 5_000_000, "document_count": 7}
    assert estimate.await_args_list[0].args[1:] == (books.company_id, "all", None)
    stream.assert_not_called()

  async def test_answers_a_failed_estimate_with_the_error_envelope(self, client: httpx.AsyncClient, books: Books, estimate: AsyncMock) -> None:
    estimate.side_effect = RuntimeError("database unavailable")
    res = await client.get(ARCHIVE, params={"estimate": "1"})
    assert (res.status_code, res.json()["error"]["code"], res.headers["cache-control"]) == (500, "INTERNAL_ERROR", NO_STORE)

  async def test_stamps_the_file_with_the_swedish_day_also_on_new_years_night(
    self, client: httpx.AsyncClient, books: Books, stream: Mock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    night = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    today = archive_endpoints.today_iso_stockholm
    monkeypatch.setattr(archive_endpoints, "today_iso_stockholm", lambda: today(night))
    res = await client.get(ARCHIVE, params={"scope": "all"})
    assert f"arkiv_full_{books.company_id}_20270101.zip" in res.headers["content-disposition"]

  async def test_streams_the_archive_of_a_company_with_gigabytes_of_underlag(
    self, client: httpx.AsyncClient, books: Books, stream: Mock, estimate: AsyncMock
  ) -> None:
    estimate.return_value = full_archive_export.ArchiveSizeEstimate(total_bytes=4 * GIB, document_bytes=4 * GIB - 8 * 1024 * 1024, document_count=4400)
    stream.side_effect = lambda *_a, **_k: chunks(b"PK", b"-zip-", b"bytes")
    with structlog.testing.capture_logs() as logged:
      res = await client.get(ARCHIVE, params={"scope": "all"})
    assert (res.status_code, res.headers["content-type"], res.headers["cache-control"]) == (200, "application/zip", NO_STORE)
    assert res.content == b"PK-zip-bytes"
    stream.assert_called_once_with(books.company_id, scope="all", period_id=None, include_documents=True)
    estimate.assert_not_awaited()
    [done] = [line for line in logged if line["event"] == "full archive generated"]
    assert done["sizeBytes"] == 12
    assert done["filename"].startswith(f"arkiv_full_{books.company_id}_")

  async def test_passes_include_documents_false_through_and_defaults_to_the_whole_company(self, client: httpx.AsyncClient, books: Books, stream: Mock) -> None:
    assert (await client.get(ARCHIVE, params={"scope": "all", "include_documents": "false"})).status_code == 200
    assert stream.call_args.kwargs == {"scope": "all", "period_id": None, "include_documents": False}
    assert (await client.get(ARCHIVE)).status_code == 200
    assert stream.call_args.kwargs == {"scope": "all", "period_id": None, "include_documents": True}

  async def test_a_bare_period_id_is_that_periods_archive(self, client: httpx.AsyncClient, books: Books, stream: Mock) -> None:
    res = await client.get(ARCHIVE, params={"period_id": str(books.period_id)})
    assert res.status_code == 200
    assert f"arkiv_{books.period_id}.zip" in res.headers["content-disposition"]
    assert stream.call_args.kwargs == {"scope": "period", "period_id": str(books.period_id), "include_documents": True}

  async def test_answers_400_for_scope_period_without_a_period_id(self, client: httpx.AsyncClient, books: Books, stream: Mock) -> None:
    res = await client.get(ARCHIVE, params={"scope": "period"})
    assert (res.status_code, res.json()) == (400, {"error": "period_id is required when scope=period"})
    assert res.headers["cache-control"] == NO_STORE
    stream.assert_not_called()

  async def test_cuts_the_download_off_and_logs_it_when_the_archive_fails_part_way(self, client: httpx.AsyncClient, books: Books, stream: Mock) -> None:
    async def failing() -> AsyncIterator[bytes]:
      yield b"PK"
      raise LookupError("Fiscal period not found")

    stream.side_effect = lambda *_a, **_k: failing()
    with structlog.testing.capture_logs() as logged, pytest.raises(Exception, match="Fiscal period not found"):
      await client.get(ARCHIVE, params={"scope": "period", "period_id": "nope"})
    [failed] = [line for line in logged if line["event"] == "full archive generation failed"]
    assert (failed["log_level"], failed["scope"], failed["bytesSent"], failed["error"]) == ("error", "period", 2, "Fiscal period not found")
    assert not [line for line in logged if line["event"] == "full archive generated"]

  async def test_stops_reading_the_archive_when_the_client_goes_away(
    self, client: httpx.AsyncClient, books: Books, stream: Mock, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    state = {"closed": False, "reads": 0}

    async def endless() -> AsyncIterator[bytes]:
      try:
        while state["reads"] < 50:
          state["reads"] += 1
          yield bytes(1024)
      finally:
        state["closed"] = True

    # The ASGI test client reads a whole body: the route's own body is read one chunk and closed here, as a client that left.
    async def left_after_one_chunk(source: AsyncIterator[bytes], hooks: StreamedBodyHooks) -> AsyncIterator[bytes]:
      body: Any = streamed_body(source, hooks)
      yield await anext(body)
      await body.aclose()

    stream.side_effect = lambda *_a, **_k: endless()
    monkeypatch.setattr(archive_endpoints, "streamed_body", left_after_one_chunk)
    with structlog.testing.capture_logs() as logged:
      assert len((await client.get(ARCHIVE)).content) == 1024
    assert state["closed"] is True
    assert state["reads"] <= 3
    [cancelled] = [line for line in logged if line["event"] == "full archive download cancelled"]
    assert cancelled["companyId"] == str(books.company_id)


async def test_times_read_in_swedish_local_time() -> None:
  assert format_stockholm_timestamp("2026-08-21T08:15:03.123Z") == "2026-08-21 10:15:03"
  assert format_stockholm_timestamp("2026-12-31T23:30:00+00:00") == "2027-01-01 00:30:00"
  assert format_stockholm_timestamp("inget datum") == "inget datum"
