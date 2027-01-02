"""Port of tests/pg/categorize-calibration-samples.pg.test.ts (6): the corpus is anonymous, any signed-in user adds to it,
nobody reads it back, and it is append-only.

Accounted held the last two by leaving out the SELECT, UPDATE and DELETE policies. Here they hold because no code does it:
the outcome route inserts and answers nothing, and only the operator's evaluation command reads."""

import re
from pathlib import Path

import httpx
import pytest
from api.reports.archive_tables import ARCHIVE_EXCLUDED_TABLES
from api.tests.fixtures.pg import Seeded, refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SOURCE = Path(__file__).resolve().parents[2]
TABLE = "categorize_calibration_samples"
COUNT = f"SELECT count(*) FROM {TABLE}"
OUTCOME = {"confidence": 0.9, "proposed_account": "5410", "booked_account": "5410"}


def application_files(pattern: str) -> set[str]:
  """The application's files matching the pattern, without the tests, the models and the migrations."""
  files = {path.relative_to(SOURCE).as_posix() for path in SOURCE.rglob("*.py") if re.search(pattern, path.read_text(encoding="utf-8"), re.IGNORECASE)}
  return {path for path in files if not path.startswith(("tests/", "models/"))}


async def test_carries_neither_company_id_nor_amount(session: AsyncSession) -> None:
  rows = await session.execute(
    text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"), {"t": TABLE}
  )
  columns = set(rows.scalars())
  assert "booked_account" in columns
  assert columns.isdisjoint({"company_id", "user_id", "amount"})


async def test_a_signed_in_user_adds_a_sample(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  assert (await client.post("/agent/categorize/outcome", json=OUTCOME)).status_code == 204
  assert await scalar(session, COUNT) == 1


async def test_the_added_row_is_never_handed_back(client: httpx.AsyncClient, tenant: Seeded) -> None:
  assert (await client.post("/agent/categorize/outcome", json=OUTCOME)).content == b""


async def test_the_corpus_reaches_no_tenant() -> None:
  # The export names it only to leave it out; the evaluation is an operator's command.
  assert application_files(rf"{TABLE}|CategorizeCalibrationSample") == {
    "agent/categorize_endpoints.py",
    "cli/agent/categorize_eval.py",
    "reports/archive_tables.py",
  }
  assert TABLE in ARCHIVE_EXCLUDED_TABLES


async def test_is_append_only() -> None:
  assert application_files(rf"(UPDATE|DELETE\s+FROM)\s+(public\.)?{TABLE}|\b(update|delete)\(CategorizeCalibrationSample") == set()


async def test_the_confidence_stays_between_0_and_1(session: AsyncSession) -> None:
  async with refused(session) as refusal:
    await session.execute(text(f"INSERT INTO {TABLE} (confidence, booked_account, was_correct) VALUES (2, '5410', true)"))
  assert refusal.sqlstate == "23514"
