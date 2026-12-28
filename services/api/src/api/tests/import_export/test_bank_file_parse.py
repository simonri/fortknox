"""POST /import/bank-file/parse (port of src/app/api/import/bank-file/parse/__tests__/route.test.ts). Requests run on the
database and the documents bucket is faked; the redirect detectors are parser_fakes' until ported."""

from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping import service as bookkeeping
from api.models.user import User
from api.sie.bank_file import endpoints
from api.sie.bank_file.parser import generate_file_hash
from api.tests.fixtures.streamed_xlsx import HANDELSBANKEN_XLSX_ROWS, XlsxSheet, streamed_xlsx
from api.tests.import_export import parser_fakes
from api.tests.import_export.conftest import insert_import
from api.tests.import_export.workbooks import cut_off_xls, xlsx
from api.tests.parties.conftest import anonymous, insert_row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

URL = "/import/bank-file/parse"
SKATTEKONTO_CSV = "\r\n".join(
  [
    '"Testbolaget AB";"556677-8899";""',
    '"";"Ingående saldo 2026-05-03";"-500"',
    '"2026-06-06";"Kostnadsränta";"-10"',
    '"";"Utgående saldo 2026-06-06";"-510"',
  ]
)
SEB_BANK_CSV = "Bokföringsdag;Valutadag;Verifikationsnummer;Text;Belopp;Saldo\n2024-01-15;2024-01-15;12345;SPOTIFY AB;-99,00;12345,67"
SWEDBANK_CSV = (
  "Radnr,Clnr,Kontonr,Produkt,Valuta,Bokfdag,Transdag,Valutadag,Referens,Text,Belopp,Saldo\n"
  + "1,8327-9,123 456 789-0,Företagskonto,SEK,2024-01-15,2024-01-15,2024-01-15,SPOTIFY,Kortköp,-99.00,12345.67"
)
BG_MAX = "01BGMAX               0120260916173035010331P\r\n"
CAMT054 = '<?xml version="1.0"?><Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.054.001.02"><BkToCstmrDbtCdtNtfctn></BkToCstmrDbtCdtNtfctn></Document>'

type Uploads = list[dict[str, Any]]


@pytest.fixture(autouse=True)
def _parsers(monkeypatch: pytest.MonkeyPatch) -> None:
  parser_fakes.install(monkeypatch)


@pytest.fixture(autouse=True)
def uploads(monkeypatch: pytest.MonkeyPatch) -> Uploads:
  calls: Uploads = []

  async def upload(path: str, data: bytes, content_type: str, *, upsert: bool) -> str | None:
    calls.append({"path": path, "data": data, "content_type": content_type, "upsert": upsert})
    return None

  monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", upload)
  return calls


async def _post(client: httpx.AsyncClient, content: str | bytes, filename: str, chosen: str | None = None) -> httpx.Response:
  data = content.encode() if isinstance(content, str) else content
  return await client.post(URL, files={"file": (filename, data, "text/csv")}, data={"format": chosen} if chosen else {})


async def _cash_account(session: AsyncSession, company: UUID, user: User, ledger: str, iban: str) -> None:
  await insert_row(session, "cash_accounts", {"company_id": company, "ledger_account": ledger, "iban": iban, "currency": "SEK", "name": ledger})


@pytest.mark.asyncio
class TestRedirects:
  """Files that are no bank statement."""

  async def test_refuses_a_skattekontoutdrag(self, client: httpx.AsyncClient, company: UUID, uploads: Uploads) -> None:
    response = await _post(client, SKATTEKONTO_CSV, "Kontoutdrag 556677-8899 2026-05-03--2026-08-01.csv")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BANK_FILE_SKATTEKONTO_DETECTED"
    assert uploads == []

  async def test_a_chosen_format_is_the_way_past(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _post(client, SKATTEKONTO_CSV, "skattekonto.skv", "generic_csv")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["detected_format"] == "generic_csv"
    assert data["headers"] == ['"Testbolaget AB";"556677-8899";""']

  @pytest.mark.parametrize("chosen", [None, "generic_csv"])
  async def test_refuses_a_bg_max_deposit_specification_whatever_the_format(self, client: httpx.AsyncClient, company: UUID, chosen: str | None) -> None:
    response = await _post(client, BG_MAX, "BGMAX.txt", chosen)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BANK_FILE_DEPOSIT_SPEC_DETECTED"

  @pytest.mark.parametrize("chosen", [None, "camt053"])
  async def test_refuses_a_camt054_notification_the_same_way(self, client: httpx.AsyncClient, company: UUID, chosen: str | None) -> None:
    response = await _post(client, CAMT054, "camt054.xml", chosen)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BANK_FILE_DEPOSIT_SPEC_DETECTED"

  async def test_parses_a_bank_file(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _post(client, SEB_BANK_CSV, "kontoutdrag.csv")
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["detected_format"], data["detected_format_name"], data["filename"], data["headers"]) == ("seb", "SEB", "kontoutdrag.csv", None)
    assert data["file_hash"] == generate_file_hash(SEB_BANK_CSV)
    [row] = data["parse_result"]["transactions"]
    assert (row["date"], row["description"], row["amount"]) == ("2024-01-15", "SPOTIFY AB", -99)


@pytest.mark.asyncio
class TestRefusals:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID, uploads: Uploads) -> None:
    response = await anonymous(app, "POST", URL, files={"file": ("swedbank.csv", SWEDBANK_CSV.encode())})
    assert response.status_code == 401
    assert uploads == []

  async def test_answers_400_without_a_file(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post(URL, data={"format": "seb"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BANK_FILE_NO_FILE"

  async def test_answers_the_size_of_a_file_over_10_mb(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _post(client, b"x" * (10 * 1024 * 1024 + 60 * 1024), "stor.csv")
    assert response.json()["error"]["code"] == "BANK_FILE_TOO_LARGE"
    assert response.json()["error"]["details"] == {"sizeMb": 10.1}

  async def test_refuses_a_file_already_imported_and_not_one_undone(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    import_id = await insert_import(session, company, user.id, file_hash=generate_file_hash(SEB_BANK_CSV), imported_count=7)
    response = await _post(client, SEB_BANK_CSV, "kontoutdrag.csv")
    assert response.json()["error"]["code"] == "BANK_FILE_DUPLICATE"
    details = response.json()["error"]["details"]
    assert (details["importId"], details["importedCount"]) == (str(import_id), 7)
    assert details["importedAt"]

    await session.execute(text("UPDATE bank_file_imports SET status = 'undone' WHERE id = :i"), {"i": import_id})
    assert (await _post(client, SEB_BANK_CSV, "kontoutdrag.csv")).status_code == 200


@pytest.mark.asyncio
class TestAccountMatch:
  """crm#1204: the answer says which cash account the file's own bank account already is."""

  async def test_answers_the_statements_account_and_the_cash_account_it_is(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await _cash_account(session, company, user, "1930", "SE5580000832799876543210")
    await _cash_account(session, company, user, "1931", "SE1280000832791234567890")
    response = await _post(client, SWEDBANK_CSV, "swedbank.csv")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["parse_result"]["account"] == {"iban": None, "clearing": "8327-9", "account_number": "123 456 789-0"}
    assert data["account_match"] == {"ledger_account": "1931", "ledger_accounts": ["1931"]}

  async def test_still_parses_when_the_cash_accounts_cannot_be_read(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*args: Any) -> None:
      raise RuntimeError("connection reset")

    monkeypatch.setattr(endpoints, "load_file_account_match", fail)
    response = await _post(client, SWEDBANK_CSV, "swedbank.csv")
    assert response.status_code == 200
    assert response.json()["data"]["account_match"] is None

  async def test_a_file_that_names_no_account_has_no_match(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await _cash_account(session, company, user, "1931", "SE1280000832791234567890")
    response = await _post(client, SEB_BANK_CSV, "kontoutdrag.csv")
    assert response.status_code == 200
    assert response.json()["data"]["account_match"] is None


@pytest.mark.asyncio
class TestOriginalArchive:
  """Parse is the one request that holds the file, so it keeps the original under the content hash."""

  async def test_archives_a_file_with_rows_without_overwriting(self, client: httpx.AsyncClient, company: UUID, uploads: Uploads) -> None:
    response = await _post(client, SEB_BANK_CSV, "kontoutdrag oktober.csv")
    assert response.status_code == 200
    file_hash = response.json()["data"]["file_hash"]
    path = f"documents/{company}/arrivals/bank_file/{file_hash}/kontoutdrag_oktober.csv"
    assert uploads == [{"path": path, "data": SEB_BANK_CSV.encode(), "content_type": "text/csv", "upsert": False}]

  async def test_still_answers_the_preview_when_the_archive_fails(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*args: Any, **kwargs: Any) -> None:
      raise RuntimeError("storage down")

    monkeypatch.setattr(bookkeeping, "upload_documents_bucket_object", down)
    assert (await _post(client, SEB_BANK_CSV, "kontoutdrag.csv")).status_code == 200

  async def test_keeps_nothing_for_a_file_refused_before_parsing(self, client: httpx.AsyncClient, company: UUID, uploads: Uploads) -> None:
    assert (await _post(client, SKATTEKONTO_CSV, "skattekonto.csv")).status_code == 400
    assert uploads == []


@pytest.mark.asyncio
class TestExcelAndColumns:
  """crm#1236: Länsförsäkringar's kontoutdrag comes as one Excel file per month."""

  async def test_parses_an_excel_kontoutdrag_and_answers_the_text_it_was_read_as(self, client: httpx.AsyncClient, company: UUID) -> None:
    workbook = xlsx(
      [
        ["Kontoutdrag oktober 2025"],
        ["Bokföringsdag", "Transaktionsdag", "Meddelande", "Belopp"],
        [date(2025, 10, 3), date(2025, 10, 1), "ICA NÄRA TESTBY", -1234.5],
      ],
      "Kontoutdrag",
    )
    response = await _post(client, workbook, "Kontoutdrag 2025-10.xlsx")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["detected_format"] == "lansforsakringar"
    [row] = data["parse_result"]["transactions"]
    assert (row["date"], row["description"], row["amount"]) == ("2025-10-03", "ICA NÄRA TESTBY", -1234.5)
    assert data["file_content"].split("\n")[1:] == ["Bokföringsdag;Transaktionsdag;Meddelande;Belopp", "2025-10-03;2025-10-01;ICA NÄRA TESTBY;-1234,5"]

  async def test_answers_no_file_content_for_a_text_file(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await _post(client, SEB_BANK_CSV, "kontoutdrag.csv")).json()["data"]["file_content"] is None

  async def test_names_the_found_and_expected_columns_when_the_chosen_bank_reads_none(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await _post(client, "Kontoutdrag oktober 2025\nDag;Vad;Summa kronor\n3 okt;ICA;-500\n", "okand.csv", "lansforsakringar")
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "BANK_FILE_COLUMNS_UNRECOGNIZED"
    assert "Kolumner i filen: Dag, Vad, Summa kronor." in error["message"]
    assert "Filen behöver en datumkolumn (Bokföringsdag, Bokföringsdatum, Transaktionsdatum eller Datum)" in error["message"]
    assert error["details"]["found_columns"] == ["Dag", "Vad", "Summa kronor"]


@pytest.mark.asyncio
class TestHandelsbankenAndUnreadable:
  """Handelsbanken's streamed Excel export answered 500 BANK_FILE_PARSE_FAILED (2026-11-16)."""

  async def test_parses_handelsbankens_export_and_keeps_the_file(self, client: httpx.AsyncClient, company: UUID, uploads: Uploads) -> None:
    response = await _post(client, streamed_xlsx(XlsxSheet(rows=HANDELSBANKEN_XLSX_ROWS)), "Handelsbanken_Account_Transactions_2026-11-16.xlsx")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["detected_format"] == "handelsbanken"
    assert [(t["date"], t["amount"]) for t in data["parse_result"]["transactions"]] == [
      ("2026-11-16", -199.5),
      ("2026-11-12", 12500),
      ("2026-11-03", -2065.75),
    ]
    assert len(uploads) == 1

  async def test_refuses_a_workbook_it_cannot_open_with_what_to_do(self, client: httpx.AsyncClient, company: UUID, uploads: Uploads) -> None:
    response = await _post(client, streamed_xlsx(XlsxSheet(rows=HANDELSBANKEN_XLSX_ROWS))[:900], "Handelsbanken 2026-11-17.xlsx")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BANK_FILE_WORKBOOK_UNREADABLE"

  async def test_refuses_an_old_excel_file_that_was_cut_off_the_same_way(self, client: httpx.AsyncClient, company: UUID, uploads: Uploads) -> None:
    response = await _post(client, cut_off_xls(), "kontoutdrag.xls")
    assert (response.status_code, response.json()["error"]["code"]) == (400, "BANK_FILE_WORKBOOK_UNREADABLE")
    assert "Excelfilen kunde inte läsas" in response.json()["error"]["message"]
    assert uploads == []

  async def test_answers_500_for_a_fault_and_logs_the_step_and_the_error_class(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    def fault(*args: Any) -> None:
      raise TypeError("a parser bug")

    monkeypatch.setattr(endpoints, "parse_bank_file", fault)
    with capture_logs() as logs:
      response = await _post(client, SEB_BANK_CSV, "kontoutdrag.csv")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "BANK_FILE_PARSE_FAILED"
    [line] = [entry for entry in logs if entry["event"] == "bank file parse failed"]
    assert (line["stage"], line["errorClass"]) == ("parse", "TypeError")
