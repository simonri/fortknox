"""A whole statement file imported (importSkattekontoFile of src/lib/import/skattekonto-file/import-file.ts), on real rows: the
rules src/app/api/v1/.../imports/skattekonto-file/__tests__/route.test.ts reads through the v1 route."""

from base64 import b64encode
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.logger import create_logger
from api.models.user import User
from api.sie.skattekonto_file import import_file
from api.sie.skattekonto_file.import_file import import_skattekonto_file
from api.tests.import_export.test_skattekonto_file_parser import MODERN_CSV, MODERN_FILENAME, SEB_BANK_CSV
from api.tests.parties.conftest import insert_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Door:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company = session, company
    self.ctx = OperationContext(session, company, user.id, create_logger("test"))

  async def send(self, content: str = MODERN_CSV, filename: str = MODERN_FILENAME, *, dry_run: bool = False, **confirmed: bool) -> Any:
    sent = {"filename": filename, "content_base64": b64encode(content.encode()).decode(), **confirmed}
    return await import_skattekonto_file(self.ctx, sent, dry_run=dry_run)

  async def refusal(self, *args: Any, **options: Any) -> str | None:
    outcome = await self.send(*args, **options)
    assert outcome.ok is False
    assert await self.stored() == (0, 0)
    return outcome.code

  async def stored(self) -> tuple[int, int]:
    """The company's (imports, rows)."""
    counts = (
      "SELECT (SELECT count(*) FROM skattekonto_file_imports WHERE company_id = :c), (SELECT count(*) FROM skattekonto_transactions WHERE company_id = :c)"
    )
    imports, rows = (await self.session.execute(text(counts), {"c": self.company})).one()
    return imports, rows


@pytest_asyncio.fixture
async def door(session: AsyncSession, company: UUID, user: User) -> Door:
  await session.execute(text("UPDATE companies SET org_number = '5566778899' WHERE id = :c"), {"c": company})
  return Door(session, company, user)


async def test_records_the_import_and_its_rows_and_books_nothing(door: Door) -> None:
  outcome = await door.send()
  assert (outcome.ok, outcome.created) == (True, True)
  data = dict(outcome.data)
  import_id, file_hash = UUID(data.pop("import_id")), data.pop("file_hash")
  assert data == {
    "imported": 9,
    "duplicates": 0,
    "promoted": 0,
    "errors": 0,
    "date_from": "2026-06-06",
    "date_to": "2026-08-01",
    "closing_saldo": 35087,
    "variant": "csv",
    "row_count": 9,
  }
  record = (await door.session.execute(text("SELECT * FROM skattekonto_file_imports WHERE id = :i"), {"i": import_id})).mappings().one()
  assert (record["company_id"], record["user_id"], record["filename"], record["file_hash"]) == (door.company, door.ctx.user_id, MODERN_FILENAME, file_hash)
  assert (record["file_variant"], record["row_count"], record["imported_count"], record["status"]) == ("csv", 9, 9, "completed")
  rows = await door.session.execute(
    text("SELECT DISTINCT source, status, file_import_id, journal_entry_id FROM skattekonto_transactions WHERE company_id = :c"), {"c": door.company}
  )
  assert [tuple(row) for row in rows] == [("file_import", "booked", import_id, None)]


async def test_refuses_a_file_already_imported(door: Door) -> None:
  first = await door.send()
  again = await door.send()
  assert (again.ok, again.code) == (False, "SKATTEKONTO_FILE_DUPLICATE")
  assert (again.details["import_id"], again.details["imported_count"]) == (first.data["import_id"], 9)
  assert isinstance(again.details["imported_at"], str)


async def test_takes_a_file_whose_earlier_import_failed(door: Door) -> None:
  await door.send()
  await door.session.execute(text("UPDATE skattekonto_file_imports SET status = 'failed' WHERE company_id = :c"), {"c": door.company})
  again = await door.send()
  assert (again.ok, again.data["duplicates"]) == (True, 9)


async def test_refuses_a_banks_file(door: Door) -> None:
  assert await door.refusal(SEB_BANK_CSV, "seb.csv") == "SKATTEKONTO_FILE_NOT_RECOGNIZED"


async def test_refuses_an_empty_file(door: Door) -> None:
  assert await door.refusal("", MODERN_FILENAME) == "SKATTEKONTO_FILE_NOT_RECOGNIZED"


async def test_refuses_a_file_without_rows(door: Door) -> None:
  assert await door.refusal('"";"Ingående saldo 2026-05-03";"0"', "skattekonto.skv") == "SKATTEKONTO_FILE_NO_ROWS"


async def test_refuses_a_file_over_10_mb(door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
  assert import_file.SKATTEKONTO_FILE_MAX_BYTES == 10 * 1024 * 1024
  size = len(MODERN_CSV.encode())
  monkeypatch.setattr(import_file, "SKATTEKONTO_FILE_MAX_BYTES", size)
  assert (await door.send(dry_run=True)).ok
  monkeypatch.setattr(import_file, "SKATTEKONTO_FILE_MAX_BYTES", size - 1)
  outcome = await door.send()
  assert (outcome.code, outcome.details) == ("SKATTEKONTO_FILE_TOO_LARGE", {"size_bytes": size})


async def test_refuses_another_companys_file_unless_confirmed(door: Door) -> None:
  other = MODERN_CSV.replace("556677-8899", "559900-1122")
  refused = await door.send(other)
  assert (refused.code, refused.details) == (
    "SKATTEKONTO_FILE_ORG_NUMBER_MISMATCH",
    {"file_org_number": "559900-1122", "file_company_name": "Testbolaget AB"},
  )
  assert await door.stored() == (0, 0)
  confirmed = await door.send(other, dry_run=True, confirm_org_number_mismatch=True)
  assert (confirmed.ok, confirmed.preview["org_number_mismatch"]) == (True, True)


async def test_refuses_a_statement_that_does_not_sum_unless_confirmed(door: Door) -> None:
  short = MODERN_CSV.replace("35 087", "35 000")
  refused = await door.send(short)
  assert (refused.code, refused.details) == (
    "SKATTEKONTO_FILE_SUM_MISMATCH",
    {"opening_saldo": -500, "closing_saldo": 35000, "events_sum": 35087, "sum_difference": -87},
  )
  assert await door.stored() == (0, 0)
  confirmed = await door.send(short, confirm_sum_mismatch=True)
  assert (confirmed.ok, confirmed.data["imported"]) == (True, 9)


async def test_a_dry_run_counts_against_the_stored_rows_and_writes_nothing(door: Door) -> None:
  for key, status, day, description, amount in (
    ("id:1", "booked", date(2026, 6, 6), "Kostnadsränta", -10),
    ("id:2", "upcoming", date(2026, 7, 13), "Avdragen skatt juni 2026", -9000),
  ):
    values = {"transaktionsdatum": day, "transaktionstext": description, "belopp_skatteverket": amount, "status": status}
    await insert_row(door.session, "skattekonto_transactions", {"company_id": door.company, "dedup_key": key, **values})
  outcome = await door.send(dry_run=True)
  assert (outcome.ok, outcome.dry_run, outcome.data) == (True, True, None)
  preview = dict(outcome.preview)
  assert len(preview.pop("file_hash")) == 64
  assert preview == {
    "filename": MODERN_FILENAME,
    "variant": "csv",
    "row_count": 9,
    "date_from": "2026-06-06",
    "date_to": "2026-08-01",
    "opening_saldo": Decimal(-500),
    "closing_saldo": Decimal(35087),
    "sum_valid": True,
    "org_number_mismatch": False,
    "would_import": 7,
    "would_skip_duplicates": 1,
    "would_promote": 1,
    "issues": [],
  }
  assert await door.stored() == (0, 2)
