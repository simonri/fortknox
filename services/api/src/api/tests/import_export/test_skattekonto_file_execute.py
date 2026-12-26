"""POST /import/skattekonto-file/execute (port of src/app/api/import/skattekonto-file/execute/__tests__/route.test.ts), on
real rows. The dedup keys and the split are skatteverket's; stand-ins translated from skattekonto-dedup.ts serve until
they land."""

import hashlib
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.js_json import js_number
from api.models.user import User
from api.skatteverket import service as skatteverket
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.parties.conftest import anonymous, as_viewer
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/import/skattekonto-file/execute"
INTEREST = {"transaktionsdatum": "2026-06-06", "transaktionstext": "Kostnadsränta", "belopp": -10}
PAYMENT = {"transaktionsdatum": "2026-07-11", "transaktionstext": "Inbetalning bokförd 260710", "belopp": 24000}


def _body(**values: Any) -> dict[str, Any]:
  return {
    "rows": [INTEREST, PAYMENT],
    "filename": "Kontoutdrag 556677-8899 2026-05-03--2026-08-01.csv",
    "file_hash": "a" * 64,
    "variant": "csv",
    "closing_saldo": 23490,
    **values,
  }


def _signature(row: Mapping[str, Any], amount: str) -> str:
  return f"{row['transaktionsdatum']}|{js_number(float(row[amount]))}|{row['transaktionstext']}"


def assign_file_dedup_keys(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  seen: dict[str, int] = defaultdict(int)
  keyed = []
  for index, row in enumerate(rows):
    signature = _signature(row, "belopp")
    seen[signature] += 1
    material = signature if seen[signature] == 1 else f"{signature}|{seen[signature]}"
    keyed.append({"row": row, "index": index, "dedup_key": f"h:{hashlib.sha256(material.encode()).hexdigest()}"})
  return keyed


def partition_file_rows(keyed: Sequence[Mapping[str, Any]], existing: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
  stored: dict[tuple[bool, str], list[str]] = defaultdict(list)
  for row in existing:
    stored[row["status"] == "booked", _signature(row, "belopp_skatteverket")].append(row["id"])
  result: dict[str, list[dict[str, Any]]] = {"to_insert": [], "promotions": [], "duplicates": []}
  for entry in keyed:
    signature = _signature(entry["row"], "belopp")
    kind = next((name for name, booked in (("duplicates", True), ("promotions", False)) if stored[booked, signature]), None)
    if kind is None:
      result["to_insert"].append(dict(entry))
    else:
      result[kind].append({"row": entry["row"], "index": entry["index"], "existing_id": stored[kind == "duplicates", signature].pop(0)})
  return result


@pytest.fixture(autouse=True)
def derived(monkeypatch: pytest.MonkeyPatch) -> list[UUID]:
  """The companies whose skattekonto account was derived after an import."""
  companies: list[UUID] = []

  async def derive(session: AsyncSession, company_id: UUID, on_error: Callable[[Exception], Any]) -> None:
    companies.append(company_id)

  fake_if_stubbed(monkeypatch, skatteverket, "assign_file_dedup_keys", assign_file_dedup_keys)
  fake_if_stubbed(monkeypatch, skatteverket, "partition_file_rows", partition_file_rows)
  monkeypatch.setattr(skatteverket, "ensure_skattekonto_account_derived", derive)
  return companies


async def _stored(session: AsyncSession, company: UUID, row: Mapping[str, Any], key: str, status: str) -> str:
  created = await session.execute(
    text(
      "INSERT INTO skattekonto_transactions (company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status) "
      + "VALUES (:c, :k, :d, :t, :b, :s) RETURNING id"
    ),
    {
      "c": company,
      "k": key,
      "d": date.fromisoformat(row["transaktionsdatum"]),
      "t": row["transaktionstext"],
      "b": row["belopp"],
      "s": status,
    },
  )
  return str(created.scalar_one())


async def _rows(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  found = await session.execute(text("SELECT * FROM skattekonto_transactions WHERE company_id = :c ORDER BY transaktionsdatum, dedup_key"), {"c": company})
  return [dict(row) for row in found.mappings()]


async def _record(session: AsyncSession, company: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM skattekonto_file_imports WHERE company_id = :c"), {"c": company})).mappings().one())


async def _import(client: httpx.AsyncClient, **values: Any) -> dict[str, Any]:
  response = await client.post(URL, json=_body(**values))
  assert response.status_code == 200, response.text
  return response.json()["data"]


async def test_requires_a_signed_in_writer(app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  assert (await anonymous(app, "POST", URL, json=_body())).status_code == 401
  await as_viewer(session, company, user)
  assert (await client.post(URL, json=_body())).status_code == 403
  assert await _rows(session, company) == []


@pytest.mark.parametrize("body", [{"filename": "x.csv"}, _body(rows=[]), _body(file_hash="A" * 64), _body(variant="pdf")])
async def test_refuses_an_invalid_payload(client: httpx.AsyncClient, company: UUID, body: dict[str, Any]) -> None:
  assert (await client.post(URL, json=body)).status_code == 400


async def test_imports_new_rows_with_the_file_they_came_from(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, derived: list[UUID]
) -> None:
  data = await _import(client, rows=[PAYMENT, INTEREST])
  record = await _record(session, company)
  assert data == {
    "import_id": str(record["id"]),
    "imported": 2,
    "duplicates": 0,
    "promoted": 0,
    "errors": 0,
    "date_from": "2026-06-06",
    "date_to": "2026-07-11",
    "closing_saldo": 23490,
  }
  assert (record["user_id"], record["status"], record["row_count"], record["imported_count"], record["error_message"]) == (user.id, "completed", 2, 2, None)
  interest, payment = await _rows(session, company)
  assert (interest["status"], interest["source"], interest["file_import_id"]) == ("booked", "file_import", record["id"])
  assert (interest["transaktionsidentitet"], interest["belopp_skatteverket"], payment["belopp_skatteverket"]) == (None, -10, 24000)
  # The stored key format is a contract: the amount as JavaScript prints it.
  assert interest["dedup_key"] == f"h:{hashlib.sha256('2026-06-06|-10|Kostnadsränta'.encode()).hexdigest()}"
  assert derived == [company]


async def test_skips_rows_already_booked_whatever_the_client_says(client: httpx.AsyncClient, session: AsyncSession, company: UUID, derived: list[UUID]) -> None:
  await _stored(session, company, INTEREST, "id:42", "booked")
  data = await _import(client)
  assert (data["imported"], data["duplicates"]) == (1, 1)
  assert len(await _rows(session, company)) == 2
  # The same file again: one record, and nothing new.
  again = await _import(client)
  assert (again["import_id"], again["imported"], again["duplicates"]) == (data["import_id"], 0, 2)
  assert (await _record(session, company))["duplicate_count"] == 2
  assert derived == [company]


async def test_books_an_upcoming_row_in_place(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  upcoming = await _stored(session, company, INTEREST, "h:deadbeef", "upcoming")
  data = await _import(client)
  assert (data["imported"], data["promoted"]) == (1, 1)
  interest, _ = await _rows(session, company)
  assert (str(interest["id"]), interest["status"], interest["dedup_key"]) == (upcoming, "booked", "h:deadbeef")
  assert (await _record(session, company))["promoted_count"] == 1


async def test_counts_a_leftover_key_conflict_as_a_duplicate(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  # Another row holds the interest's key, so the split sees a new row and the batch meets the unique key.
  key = f"h:{hashlib.sha256('2026-06-06|-10|Kostnadsränta'.encode()).hexdigest()}"
  await _stored(session, company, {**INTEREST, "transaktionstext": "Ändrad text"}, key, "booked")
  data = await _import(client)
  assert (data["imported"], data["duplicates"], data["errors"]) == (1, 1, 0)


async def test_reports_rows_the_database_refuses(client: httpx.AsyncClient, session: AsyncSession, company: UUID, derived: list[UUID]) -> None:
  await session.execute(text("ALTER TABLE skattekonto_transactions ADD CONSTRAINT refuse_all CHECK (belopp_skatteverket IS NULL) NOT VALID"))
  data = await _import(client)
  assert (data["imported"], data["errors"]) == (0, 2)
  record = await _record(session, company)
  assert record["status"] == "failed"
  assert record["error_message"].startswith("2 rader kunde inte importeras: ")
  assert derived == []


async def test_answers_500_when_the_import_cannot_be_recorded(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  await session.execute(text("ALTER TABLE skattekonto_file_imports ADD CONSTRAINT refuse_all CHECK (filename = '') NOT VALID"))
  response = await client.post(URL, json=_body())
  assert (response.status_code, response.json()["error"]["code"]) == (500, "SKATTEKONTO_FILE_IMPORT_RECORD_FAILED")
  assert await _rows(session, company) == []


async def test_answers_500_when_the_rows_cannot_be_read(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  def broken(*_args: Any) -> Any:
    raise RuntimeError("secret detail")

  monkeypatch.setattr(skatteverket, "partition_file_rows", broken)
  response = await client.post(URL, json=_body())
  assert (response.status_code, response.json()["error"]["code"]) == (500, "SKATTEKONTO_FILE_EXECUTE_FAILED")
  assert "secret detail" not in response.text
