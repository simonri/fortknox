"""The opening balance routes (ports of src/app/api/import/opening-balance/{parse,split-per-project,correct-inline}/__tests__,
correct/__tests__/{route,cascade-route}.test.ts and __tests__/{execute,correct}.test.ts). The TS mocked the engine and the
database; here every verifikat is booked for real, and the split service, a stub until import_export.api.08, is faked."""

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import journal_rpc, posting_port
from api.models.user import User
from api.sie import service as sie
from api.sie.opening_balance import cascade, service
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.fixtures.streamed_xlsx import XlsxSheet, streamed_xlsx
from api.tests.import_export.workbooks import cut_off_xls, xlsx
from api.tests.parties.conftest import anonymous, row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

URL = "/import/opening-balance"
SPLIT = f"{URL}/split-per-project"
BALANCE: list[list[Any]] = [["Kontonr", "Kontonamn", "Debet", "Kredit"], ["1930", "Bankkontot", 50000, 0], ["2099", "Årets resultat", 0, 50000]]


def _lines(*lines: tuple[str, float, float]) -> list[dict[str, Any]]:
  return [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines]


BOOKED = _lines(("1930", 50000, 0), ("2099", 0, 50000))
CORRECTED = _lines(("1930", 55000, 0), ("2099", 0, 50000), ("2440", 0, 5000))


async def _refusal(response: httpx.Response) -> tuple[int, str]:
  return response.status_code, response.json()["error"]["code"]


async def _book(client: httpx.AsyncClient, period: UUID, lines: list[dict[str, Any]] = BOOKED) -> str:
  """A year's ingående balans, booked through the execute route."""
  response = await client.post(f"{URL}/execute", json={"fiscal_period_id": str(period), "lines": lines})
  assert response.status_code == 200, response.text
  return response.json()["data"]["journal_entry_id"]


async def _correct(client: httpx.AsyncClient, period: UUID, lines: list[dict[str, Any]] = CORRECTED, **body: Any) -> httpx.Response:
  return await client.post(f"{URL}/correct", json={"fiscal_period_id": str(period), "lines": lines, **body})


async def _entries(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  found = await session.execute(
    text("""
      SELECT id::text AS id, voucher_series || voucher_number AS voucher, entry_date::text AS entry_date, description, source_type, status
        FROM journal_entries WHERE company_id = :c ORDER BY voucher_number, entry_date
    """),
    {"c": company},
  )
  return [dict(entry) for entry in found.mappings()]


async def _net(session: AsyncSession, entry_id: str) -> dict[str, float]:
  """Debit minus credit per account, without what a rättelse struck."""
  found = await session.execute(
    text("SELECT account_number, sum(debit_amount - credit_amount) FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) GROUP BY 1 ORDER BY 1"),
    {"e": entry_id},
  )
  return {account: float(net) for account, net in found}


async def _pointer(session: AsyncSession, period: UUID) -> tuple[bool, str | None]:
  stored = await row(session, "fiscal_periods", period)
  entry = stored["opening_balance_entry_id"]
  return stored["opening_balances_set"], None if entry is None else str(entry)


async def _lock_date(session: AsyncSession, company: UUID, user: User, day: date) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, :day)
      ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
    """),
    {"u": user.id, "c": company, "day": day},
  )


async def _bokslut(session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
  """A posted year-end verifikat in the year."""
  await posting_port.post_journal_entry(
    session,
    company,
    user.id,
    event=dict,
    input_={
      "fiscal_period_id": str(period),
      "entry_date": f"{(await row(session, 'fiscal_periods', period))['period_end']}",
      "description": "Bokslut",
      "source_type": "year_end",
      "lines": _lines(("1930", 1, 0), ("2099", 0, 1)),
    },
  )


async def _closed(session: AsyncSession, period: UUID) -> None:
  await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": period})


async def _locked(session: AsyncSession, period: UUID) -> None:
  await session.execute(text("UPDATE fiscal_periods SET locked_at = :now WHERE id = :p"), {"p": period, "now": datetime.now(UTC)})


@pytest_asyncio.fixture
async def year(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_fiscal_period(session, user.id, company)


@pytest_asyncio.fixture
async def next_year(session: AsyncSession, company: UUID, user: User, year: UUID) -> UUID:
  return await insert_fiscal_period(session, user.id, company, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")


@pytest.mark.asyncio
class TestParse:
  async def _post(self, client: httpx.AsyncClient, data: bytes | None, name: str = "balans.xlsx", **form: str) -> httpx.Response:
    files = {"file": (name, data)} if data is not None else None
    return await client.post(f"{URL}/parse", files=files, data=form or {"x": "y"})

  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", f"{URL}/parse", files={"file": ("balans.xlsx", xlsx(BALANCE))})).status_code == 401

  async def test_refuses_what_it_cannot_read(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await _refusal(await self._post(client, None)) == (400, "OB_NO_FILE")
    assert await _refusal(await self._post(client, xlsx(BALANCE), "balans.pdf")) == (400, "OB_INVALID_FORMAT")
    assert await _refusal(await self._post(client, xlsx(BALANCE), column_overrides="{not json")) == (400, "OB_INVALID_COLUMN_OVERRIDES")
    assert await _refusal(await self._post(client, b"0" * (10 * 1024 * 1024 + 1))) == (400, "OB_FILE_TOO_LARGE")

  async def test_answers_the_rows_of_a_readable_balance(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await self._post(client, xlsx(BALANCE, "Balans"))
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["filename"], data["sheet_name"], data["total_debit"], data["total_credit"]) == ("balans.xlsx", "Balans", 50000, 50000)
    assert data["is_balanced"] is True
    assert data["detected_columns"] == {
      "account_number_col": 0,
      "account_name_col": 1,
      "layout": "debit_credit",
      "balance_col": None,
      "debit_col": 2,
      "credit_col": 3,
      "confidence": 1,
    }
    assert data["rows"][0] == {
      "row_index": 2,
      "account_number": "1930",
      "account_name": "Bankkontot",
      "debit_amount": 50000,
      "credit_amount": 0,
      "is_valid": True,
      "validation_errors": [],
      "bas_match": "Företagskonto",
    }

  async def test_reads_a_workbook_from_a_streaming_zip_writer(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await self._post(client, streamed_xlsx(XlsxSheet(rows=BALANCE)))
    assert len(response.json()["data"]["rows"]) == 2

  async def test_refuses_a_workbook_it_cannot_open_with_what_to_do(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await self._post(client, streamed_xlsx(XlsxSheet(rows=BALANCE))[:600])
    assert await _refusal(response) == (400, "IMPORT_WORKBOOK_UNREADABLE")
    error = response.json()["error"]
    assert "spara den utan lösenord som Excel-arbetsbok (.xlsx) eller som CSV" in error["message"]
    assert "save it without a password as an Excel workbook (.xlsx) or as CSV" in error["message_en"]

  async def test_refuses_an_old_excel_file_that_was_cut_off_the_same_way(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await _refusal(await self._post(client, cut_off_xls(), "balans.xls")) == (400, "IMPORT_WORKBOOK_UNREADABLE")

  async def test_reads_a_net_balance_by_the_mapping_the_user_made(self, client: httpx.AsyncClient, company: UUID) -> None:
    csv = b"A;B;C\n1930;1 000,50;x\n1930;1,00;x\n2099;-900,00;x\n3001;-1;x\n12;5;x\nSumma;1;x\n"
    mapping = {"account_number_col": 0, "account_name_col": None, "layout": "net", "balance_col": 1, "debit_col": None, "credit_col": None, "confidence": 1}
    data = (await self._post(client, csv, "balans.csv", column_overrides=json.dumps(mapping))).json()["data"]
    assert [(r["account_number"], r["debit_amount"], r["credit_amount"], r["is_valid"]) for r in data["rows"]] == [
      ("1930", 1001.5, 0, True),
      ("2099", 0, 900, True),
      ("3001", 0, 1, False),
    ]
    assert [notice["code"] for notice in data["notices"]] == ["ob_duplicate_account", "ob_invalid_account_row", "ob_unbalanced"]
    assert data["warnings"][-1] == "Debet (1001.50) och kredit (901.00) balanserar inte: differens: 100.50 SEK"

  async def test_names_the_bank_when_a_bank_statement_was_uploaded(self, client: httpx.AsyncClient, company: UUID) -> None:
    csv = b"Radnr,Bokfdag,Referens,Belopp,Saldo\n1,2026-01-02,Hyra,-100.00,900.00\n"
    data = (await self._post(client, csv, "konto.csv")).json()["data"]
    assert (data["rows"], data["detected_bank_format"]) == ([], "Swedbank")


@pytest.mark.asyncio
class TestExecute:
  async def _post(self, client: httpx.AsyncClient, period: UUID, lines: list[dict[str, Any]] = BOOKED) -> httpx.Response:
    return await client.post(f"{URL}/execute", json={"fiscal_period_id": str(period), "lines": lines})

  async def test_answers_401_when_unauthenticated(self, app: FastAPI, year: UUID) -> None:
    assert (await anonymous(app, "POST", f"{URL}/execute", json={"fiscal_period_id": str(year), "lines": BOOKED})).status_code == 401

  async def test_refuses_a_bad_body_and_an_unknown_year(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(f"{URL}/execute", json={"fiscal_period_id": "not-a-uuid", "lines": []})).status_code == 400
    assert await _refusal(await self._post(client, uuid4())) == (404, "OB_PERIOD_NOT_FOUND")

  async def test_books_the_balances_and_links_the_year(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, year: UUID) -> None:
    response = await self._post(client, year, [*BOOKED, *_lines(("1930", 0, 0))])
    assert response.status_code == 200, response.text
    [entry] = await _entries(session, company)
    assert response.json()["data"] == {
      "success": True,
      "journal_entry_id": entry["id"],
      "fiscal_period_id": str(year),
      "lines_created": 2,
      "total_debit": 50000,
      "total_credit": 50000,
    }
    assert entry == {
      "id": entry["id"],
      "voucher": "A1",
      "entry_date": "2026-01-01",
      "description": "Ingående balanser (Excel-import)",
      "source_type": "opening_balance",
      "status": "posted",
    }
    assert await _net(session, entry["id"]) == {"1930": 50000, "2099": -50000}
    assert await _pointer(session, year) == (True, entry["id"])

  async def test_adds_the_accounts_the_chart_lacks(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, year: UUID) -> None:
    await self._post(client, year, _lines(("1930", 100, 0), ("2997", 0, 100)))
    found = await session.execute(
      text("SELECT account_number, account_name, account_type, normal_balance FROM chart_of_accounts WHERE company_id = :c ORDER BY 1"), {"c": company}
    )
    accounts = {account[0]: tuple(account)[1:] for account in found}
    assert accounts["1930"] == ("Företagskonto", "asset", "debit")
    assert accounts["2997"] == ("Konto 2997", "liability", "credit")

  async def test_refuses_a_second_ingaende_balans(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, year: UUID) -> None:
    booked = await _book(client, year)
    response = await self._post(client, year)
    assert await _refusal(response) == (409, "OB_PERIOD_ALREADY_HAS_BALANCES")
    assert response.json()["error"]["details"]["existingEntryId"] == booked

    # A posted IB the year has no pointer to, as one booked as an ordinary voucher.
    await session.execute(text("UPDATE fiscal_periods SET opening_balances_set = false WHERE id = :p"), {"p": year})
    await session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = NULL WHERE id = :p"), {"p": year})
    response = await self._post(client, year)
    assert await _refusal(response) == (409, "OB_PERIOD_ALREADY_HAS_BALANCES")
    assert response.json()["error"]["details"]["existingEntryId"] == booked
    assert len(await _entries(session, company)) == 1

  @pytest.mark.parametrize(
    ("lines", "code"),
    [
      (_lines(("1930", 50000, 0), ("2099", 0, 40000)), "OB_UNBALANCED"),
      (_lines(("3001", 0, 50000), ("1930", 50000, 0)), "OB_PNL_ACCOUNT"),
      (_lines(("1930", 50000, 0), ("2099", 0, 0)), "OB_TOO_FEW_LINES"),
    ],
  )
  async def test_refuses_lines_that_are_no_opening_balance(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, year: UUID, lines: list[dict[str, Any]], code: str
  ) -> None:
    assert await _refusal(await self._post(client, year, lines)) == (400, code)
    assert await _entries(session, company) == []

  async def test_refuses_a_closed_a_locked_and_a_year_behind_the_lock_date(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID, next_year: UUID
  ) -> None:
    await _closed(session, year)
    assert await _refusal(await self._post(client, year)) == (400, "OB_PERIOD_CLOSED")
    await _lock_date(session, company, user, date(2027, 1, 31))
    assert await _refusal(await self._post(client, next_year)) == (409, "OB_SET_COMPANY_LOCK_DATE")
    await _locked(session, next_year)
    assert await _refusal(await self._post(client, next_year)) == (400, "OB_PERIOD_LOCKED")


@pytest.mark.asyncio
class TestCorrect:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, year: UUID) -> None:
    assert (await anonymous(app, "POST", f"{URL}/correct", json={"fiscal_period_id": str(year), "lines": CORRECTED})).status_code == 401

  async def test_refuses_a_bad_body_an_unknown_year_and_one_without_balances(self, client: httpx.AsyncClient, year: UUID) -> None:
    assert (await client.post(f"{URL}/correct", json={"fiscal_period_id": "x", "lines": []})).status_code == 400
    assert await _refusal(await _correct(client, uuid4())) == (404, "OB_PERIOD_NOT_FOUND")
    assert await _refusal(await _correct(client, year)) == (409, "OB_CORRECT_NO_EXISTING")

  async def test_books_the_corrected_balances_relinks_the_year_and_stornoes_the_old(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID
  ) -> None:
    old = await _book(client, year)
    # A lock date before the year does not stop it.
    await _lock_date(session, company, user, date(2025, 12, 31))
    response = await _correct(client, year)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    original, corrected, storno = await _entries(session, company)
    assert data == {
      "success": True,
      "journal_entry_id": corrected["id"],
      "reversed_entry_id": old,
      "fiscal_period_id": str(year),
      "lines_created": 3,
      "total_debit": 55000,
      "total_credit": 55000,
    }
    assert (original["id"], original["status"]) == (old, "reversed")
    # BFL 5 kap 5 §: it names the verifikat it corrects.
    assert corrected["description"] == "Ingående balanser (korrigerade, rättelse av A1)"
    assert (corrected["voucher"], corrected["source_type"], corrected["status"]) == ("A2", "opening_balance", "posted")
    assert (storno["source_type"], storno["status"]) == ("storno", "posted")
    assert await _net(session, storno["id"]) == {"1930": -50000, "2099": 50000}
    assert await _pointer(session, year) == (True, corrected["id"])

  async def test_refuses_a_member_with_nothing_booked(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID) -> None:
    await _book(client, year)
    await session.execute(text("UPDATE company_members SET role = 'member' WHERE user_id = :u"), {"u": user.id})
    assert await _refusal(await _correct(client, year)) == (403, "FORBIDDEN")
    assert len(await _entries(session, company)) == 1

  async def test_refuses_a_locked_a_closed_a_year_behind_the_lock_date_and_unbalanced_lines(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID
  ) -> None:
    await _book(client, year)
    assert await _refusal(await _correct(client, year, _lines(("1930", 50000, 0), ("2099", 0, 40000)))) == (400, "OB_UNBALANCED")
    await _lock_date(session, company, user, date(2026, 2, 28))
    response = await _correct(client, year)
    assert await _refusal(response) == (409, "OB_COMPANY_LOCK_DATE")
    assert response.json()["error"]["details"] == {"lockDate": "2026-02-28", "entryDate": "2026-01-01"}
    await _locked(session, year)
    assert await _refusal(await _correct(client, year)) == (400, "OB_PERIOD_LOCKED")
    await _closed(session, year)
    assert await _refusal(await _correct(client, year)) == (400, "OB_PERIOD_CLOSED")
    assert len(await _entries(session, company)) == 1

  async def test_refuses_a_year_with_a_bokslut(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID) -> None:
    await _book(client, year)
    await _bokslut(session, company, user, year)
    assert await _refusal(await _correct(client, year)) == (409, "OB_CORRECT_YEAR_END_EXISTS")
    assert len(await _entries(session, company)) == 2

  async def test_a_failed_read_of_the_bokslut_counts_as_none(
    self, client: httpx.AsyncClient, session: AsyncSession, year: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await _book(client, year)

    async def fails(*_args: Any) -> bool:
      raise DBAPIError("SELECT", {}, Exception("canceling statement due to statement timeout"))

    monkeypatch.setattr(service, "has_year_end", fails)
    assert (await _correct(client, year)).status_code == 200

  async def test_names_the_lock_date_when_it_moved_after_the_check(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await _book(client, year)
    await _lock_date(session, company, user, date(2026, 2, 28))

    async def unlocked(_ctx: Any) -> None:
      return None

    monkeypatch.setattr(service, "read_lock_date", unlocked)
    assert await _refusal(await _correct(client, year)) == (409, "OB_COMPANY_LOCK_DATE")
    assert len(await _entries(session, company)) == 1


@pytest.mark.asyncio
class TestFailedCorrection:
  """Whichever step fails, the year keeps one live, linked ingående balans."""

  def _refuse_storno(self, monkeypatch: pytest.MonkeyPatch, *refused: int) -> None:
    """The nth storno (from 1) fails."""
    reverse, calls = posting_port.reverse_journal_entry, []

    async def storno(*args: Any, **kwargs: Any) -> Any:
      calls.append(kwargs["entry_id"])
      if len(calls) in refused:
        raise RuntimeError("storno failed")
      return await reverse(*args, **kwargs)

    monkeypatch.setattr(posting_port, "reverse_journal_entry", storno)

  def _refuse_relink(self, monkeypatch: pytest.MonkeyPatch, *refused: int) -> None:
    relink, calls = service.replace_period_opening_balance_link, []

    async def link(*args: Any) -> None:
      calls.append(args[3])
      if len(calls) in refused:
        raise journal_rpc.RpcError("relink boom")
      await relink(*args)

    monkeypatch.setattr(service, "replace_period_opening_balance_link", link)

  async def _failed(self, client: httpx.AsyncClient, year: UUID, old: str) -> tuple[str, list[str]]:
    """The new entry's id and the audited phases; both entries are named in the answer and the log."""
    with capture_logs() as logs:
      response = await _correct(client, year)
    assert await _refusal(response) == (500, "OB_CORRECT_FAILED")
    details = response.json()["error"]["details"]
    assert details["oldEntryId"] == old
    audits = [entry for entry in logs if entry.get("auditEvent") == "opening_balance.correction_failed"]
    assert {(entry["newEntryId"], entry["oldEntryId"]) for entry in audits} == {(details["newEntryId"], old)}
    return details["newEntryId"], [entry["phase"] for entry in audits]

  async def test_points_the_year_back_when_the_old_one_cannot_be_stornoed(
    self, client: httpx.AsyncClient, session: AsyncSession, year: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    old = await _book(client, year)
    self._refuse_storno(monkeypatch, 1)
    new, phases = await self._failed(client, year, old)
    assert phases == ["sequence_failed", "compensated"]
    assert await _pointer(session, year) == (True, old)
    assert [(await row(session, "journal_entries", UUID(entry)))["status"] for entry in (old, new)] == ["posted", "reversed"]

  async def test_stornoes_only_the_new_one_when_the_year_cannot_be_relinked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, year: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    old = await _book(client, year)
    self._refuse_relink(monkeypatch, 1)
    new, phases = await self._failed(client, year, old)
    assert phases == ["sequence_failed", "compensated"]
    assert await _pointer(session, year) == (True, old)
    assert {entry["id"]: entry["status"] for entry in await _entries(session, company) if entry["source_type"] != "storno"} == {
      old: "posted",
      new: "reversed",
    }

  async def test_still_stornoes_the_new_one_when_the_year_cannot_be_pointed_back(
    self, client: httpx.AsyncClient, session: AsyncSession, year: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    old = await _book(client, year)
    self._refuse_storno(monkeypatch, 1)
    self._refuse_relink(monkeypatch, 2)
    new, phases = await self._failed(client, year, old)
    assert phases == ["sequence_failed", "relink_back_failed", "compensated"]
    assert [(await row(session, "journal_entries", UUID(entry)))["status"] for entry in (old, new)] == ["posted", "reversed"]

  async def test_answers_a_storno_of_the_new_one_that_fails_too(
    self, client: httpx.AsyncClient, session: AsyncSession, year: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    old = await _book(client, year)
    self._refuse_relink(monkeypatch, 1)
    self._refuse_storno(monkeypatch, 1)
    _, phases = await self._failed(client, year, old)
    assert phases == ["sequence_failed", "compensation_failed"]
    assert await _pointer(session, year) == (True, old)


@pytest.mark.asyncio
class TestCascade:
  async def test_carries_the_change_into_the_later_years(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID, next_year: UUID
  ) -> None:
    await _book(client, year)
    old_next = await _book(client, next_year, _lines(("1930", 70000, 0), ("2099", 0, 70000)))
    without = await insert_fiscal_period(session, user.id, company, period_start=date(2028, 1, 1), period_end=date(2028, 12, 31), name="2028")

    result = (await _correct(client, year, cascade=True)).json()["data"]["cascade"]

    _, new_next = await _pointer(session, next_year)
    assert new_next is not None
    assert result == {
      "corrected": [{"fiscal_period_id": str(next_year), "period_name": "2027", "journal_entry_id": new_next, "reversed_entry_id": old_next}],
      "skipped": [{"fiscal_period_id": str(without), "period_name": "2028", "reason": "no_opening_balance"}],
    }
    assert await _net(session, new_next) == {"1930": 75000, "2099": -70000, "2440": -5000}
    texts = await session.execute(
      text("SELECT line_description FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY sort_order"), {"e": new_next}
    )
    kept = list(texts.scalars())
    # The year's own lines are read in id order.
    assert (sorted(kept[:2]), kept[2:]) == (["IB 1930", "IB 2099"], ["IB-rättelse 1930", "IB-rättelse 2440"])
    entry = await row(session, "journal_entries", UUID(new_next))
    assert entry["description"] == "Ingående balanser (korrigerade, rättelse av A1)"

  @pytest.mark.parametrize("reason", ["closed", "locked", "lock_date", "year_end"])
  async def test_reports_a_year_it_may_not_touch(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID, next_year: UUID, reason: str
  ) -> None:
    old = await _book(client, next_year)
    if reason == "closed":
      await _closed(session, next_year)
    elif reason == "locked":
      await _locked(session, next_year)
    elif reason == "year_end":
      await _bokslut(session, company, user, next_year)
    result = await cascade.cascade_opening_balance_correction(
      session,
      company,
      user.id,
      base_period_start="2026-01-01",
      deltas={"1930": 1, "2099": -1},  # type: ignore[dict-item]
      lock_date="2027-01-31" if reason == "lock_date" else None,
      log=structlog.get_logger("test"),
    )
    assert result == {"corrected": [], "skipped": [{"fiscal_period_id": str(next_year), "period_name": "2027", "reason": reason}]}
    assert await _pointer(session, next_year) == (True, old)

  async def test_leaves_the_later_years_alone_unless_asked(self, client: httpx.AsyncClient, session: AsyncSession, year: UUID, next_year: UUID) -> None:
    await _book(client, year)
    later = await _book(client, next_year)
    assert "cascade" not in (await _correct(client, year)).json()["data"]
    assert await _pointer(session, next_year) == (True, later)

  async def test_answers_the_correction_when_the_cascade_breaks(
    self, client: httpx.AsyncClient, session: AsyncSession, year: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    old = await _book(client, year)

    async def broken(*_args: Any, **_kwargs: Any) -> Any:
      raise RuntimeError("cascade blew up")

    monkeypatch.setattr(service, "cascade_opening_balance_correction", broken)
    response = await _correct(client, year, cascade=True)
    assert response.status_code == 200
    assert response.json()["data"]["cascade"] == {"corrected": [], "skipped": [], "failed": True}
    assert (await _pointer(session, year))[1] != old


@pytest.mark.asyncio
class TestCorrectInline:
  async def _post(self, client: httpx.AsyncClient, period: UUID, **body: Any) -> httpx.Response:
    return await client.post(f"{URL}/correct-inline", json={"fiscal_period_id": str(period), **body})

  async def _strike(self, session: AsyncSession, entry: str, account: str) -> list[str]:
    found = await session.execute(
      text("SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) AND account_number = :a"), {"e": entry, "a": account}
    )
    return list(found.scalars())

  ADDED = _lines(("1930", 55000, 0), ("2440", 0, 5000))

  async def test_answers_401_when_unauthenticated(self, app: FastAPI, year: UUID) -> None:
    body = {"fiscal_period_id": str(year), "strike_line_ids": [], "new_lines": self.ADDED}
    assert (await anonymous(app, "POST", f"{URL}/correct-inline", json=body)).status_code == 401

  async def test_refuses_an_empty_rattelse_an_unknown_and_a_closed_year(self, client: httpx.AsyncClient, session: AsyncSession, year: UUID) -> None:
    await _book(client, year)
    assert (await self._post(client, year, strike_line_ids=[], new_lines=[])).status_code == 400
    assert await _refusal(await self._post(client, uuid4(), new_lines=self.ADDED)) == (404, "OB_PERIOD_NOT_FOUND")
    await _closed(session, year)
    assert await _refusal(await self._post(client, year, new_lines=self.ADDED)) == (400, "OB_PERIOD_CLOSED")

  async def test_refuses_a_year_with_a_bokslut(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, year: UUID) -> None:
    await _book(client, year)
    await _bokslut(session, company, user, year)
    assert await _refusal(await self._post(client, year, new_lines=self.ADDED)) == (409, "OB_CORRECT_YEAR_END_EXISTS")

  @pytest.mark.parametrize("asked", [True, False])
  async def test_corrects_in_the_same_verifikat_and_the_later_years_when_asked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, year: UUID, next_year: UUID, asked: bool
  ) -> None:
    entry, later = await _book(client, year), await _book(client, next_year)
    struck = await self._strike(session, entry, "1930")
    response = await self._post(client, year, strike_line_ids=struck, new_lines=self.ADDED, **({"cascade": True} if asked else {}))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["success"], data["journal_entry_id"]) == (True, entry)
    assert (data["rattelse"]["struck_count"], data["rattelse"]["added_count"]) == (1, 2)
    assert await _net(session, entry) == {"1930": 55000, "2099": -50000, "2440": -5000}
    if asked:
      corrected = {"fiscal_period_id": str(next_year), "period_name": "2027", "journal_entry_id": later, "reversed_entry_id": None}
      assert data["cascade"] == {"corrected": [corrected], "skipped": []}
      assert await _net(session, later) == {"1930": 55000, "2099": -50000, "2440": -5000}
    else:
      assert "cascade" not in data
      assert await _net(session, later) == {"1930": 50000, "2099": -50000}
    assert len(await _entries(session, company)) == 2

  async def test_shows_the_rule_a_rattelse_breaks(self, client: httpx.AsyncClient, session: AsyncSession, year: UUID) -> None:
    entry = await _book(client, year)
    response = await self._post(client, year, strike_line_ids=await self._strike(session, entry, "1930"), new_lines=_lines(("1930", 55000, 0)))
    assert await _refusal(response) == (409, "OB_INLINE_REFUSED")
    assert "balanserar inte" in response.json()["error"]["message"]
    assert await _net(session, entry) == {"1930": 50000, "2099": -50000}


@pytest.mark.asyncio
class TestSplitPerProject:
  PERIOD = "550e8400-e29b-41d4-a716-446655440000"

  @pytest.fixture
  def answers(self, monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, Any]], list[Any]]:
    """The split service answers this; the calls it got."""
    calls: list[Any] = []

    def answer(outcome: dict[str, Any]) -> list[Any]:
      async def split(_session: Any, company_id: UUID, user_id: UUID, **input_: Any) -> dict[str, Any]:
        calls.append((company_id, user_id, input_))
        return outcome

      monkeypatch.setattr(sie, "preview_opening_balance_split", split)
      monkeypatch.setattr(sie, "split_opening_balances_per_project", split)
      return calls

    return answer

  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", SPLIT, params={"fiscal_period_id": self.PERIOD})).status_code == 401
    assert (await anonymous(app, "POST", SPLIT, json={"fiscal_period_id": self.PERIOD})).status_code == 401

  async def test_refuses_a_missing_or_malformed_year(self, client: httpx.AsyncClient, company: UUID, answers: Any) -> None:
    calls = answers({"ok": True, "data": {}})
    assert (await client.get(SPLIT)).status_code == 400
    assert (await client.post(SPLIT, json={"fiscal_period_id": "not-a-uuid"})).status_code == 400
    assert calls == []

  async def test_answers_404_for_a_year_the_company_does_not_have(self, client: httpx.AsyncClient, company: UUID, answers: Any) -> None:
    answers({"ok": False, "code": "OB_PERIOD_NOT_FOUND"})
    assert await _refusal(await client.get(SPLIT, params={"fiscal_period_id": self.PERIOD})) == (404, "OB_PERIOD_NOT_FOUND")
    assert await _refusal(await client.post(SPLIT, json={"fiscal_period_id": self.PERIOD})) == (404, "OB_PERIOD_NOT_FOUND")

  async def test_previews_for_the_active_company(self, client: httpx.AsyncClient, company: UUID, user: User, answers: Any) -> None:
    preview = {"fiscal_period_id": self.PERIOD, "accounts_to_change": 1, "can_apply": True}
    calls = answers({"ok": True, "data": preview})
    response = await client.get(SPLIT, params={"fiscal_period_id": self.PERIOD})
    assert (response.status_code, response.json()["data"]) == (200, preview)
    assert calls == [(company, user.id, {"fiscal_period_id": self.PERIOD})]

  async def test_applies_the_reviewed_split(self, client: httpx.AsyncClient, company: UUID, user: User, answers: Any) -> None:
    applied = {"journal_entry_id": "ib-1", "applied": True, "accounts_changed": ["1470"]}
    calls = answers({"ok": True, "data": applied})
    response = await client.post(SPLIT, json={"fiscal_period_id": self.PERIOD, "expected_fingerprint": "abc123"})
    assert (response.status_code, response.json()["data"]) == (200, applied)
    assert calls == [(company, user.id, {"fiscal_period_id": self.PERIOD, "expected_fingerprint": "abc123"})]

  @pytest.mark.parametrize(
    ("outcome", "message"),
    [
      ({"code": "OB_SPLIT_PERIOD_LOCKED"}, "Inställningar › Bokföring › Räkenskapsår › Lås upp"),
      ({"code": "OB_SPLIT_PERIOD_CLOSED"}, "Inställningar › Bokföring › Räkenskapsår › Öppna igen"),
      ({"code": "OB_SPLIT_DIMENSION_UNRESOLVED", "messageSv": "Följande objekt med saldo finns inte: P7 (dimension 6)."}, "P7"),
    ],
  )
  async def test_says_what_stops_the_split(self, client: httpx.AsyncClient, company: UUID, answers: Any, outcome: dict[str, Any], message: str) -> None:
    answers({"ok": False, **outcome})
    response = await client.post(SPLIT, json={"fiscal_period_id": self.PERIOD})
    assert await _refusal(response) == (409, outcome["code"])
    assert message in response.json()["error"]["message"]
