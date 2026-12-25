"""Port of tests/pg/salary-payment-file-versions.pg.test.ts (20261015230000_salary_payment_file_versions): a salary
run's pain.001 version (its MsgId and EndToEndIds) moves only by archiving a file that carries the person's
confirmation that the earlier file was not approved at the bank, and only by one. Nothing else can change it: not a
re-download, not an unconfirmed file, not a direct UPDATE of the run. All 7 cases run; the member's context is
company_scope, since Fortknox has no RLS (PLAN 4.1 step 4)."""

import hashlib
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.salary import SalaryRun
from api.tests.fixtures.payroll import insert_row, insert_salary_run
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

XML = '<?xml version="1.0" encoding="UTF-8"?><Document>lön</Document>'
XML_BYTES = XML.encode()
PAYMENT_DATE = date(2026, 10, 23)

NEEDS_CONFIRMATION = "needs the confirmation"
NOT_NEXT = "neither the run's current payment file version"
ONLY_PAIN001 = "only a pain.001 payment file has versions"
BY_HAND = "changes only by archiving a confirmed new version"


async def _seed(session: AsyncSession) -> tuple[Seeded, UUID]:
  seeded = await seed_company(session)
  return seeded, await insert_salary_run(session, seeded.company_id, seeded.user_id, payment_date=PAYMENT_DATE, status="booked")


async def _archive(session: AsyncSession, seeded: Seeded, run_id: UUID, version: int | None, *, file_format: str = "pain001", **columns: Any) -> UUID:
  """Archives a file; version None leaves the version columns to their defaults."""
  pain = file_format == "pain001"
  file_id = uuid4()
  await insert_row(
    session,
    "salary_payment_files",
    {
      "id": file_id,
      "company_id": seeded.company_id,
      "salary_run_id": run_id,
      "user_id": seeded.user_id,
      "format": file_format,
      "filename": "pain001_lon_2026-10.xml" if pain else "bg_lb_lon_2026-10.txt",
      "content_type": "application/xml" if pain else "text/plain",
      "charset": "utf-8" if pain else "iso-8859-1",
      "content": XML,
      "sha256": hashlib.sha256(XML_BYTES).hexdigest(),
      "byte_size": len(XML_BYTES),
      "payment_date": PAYMENT_DATE,
      "employee_count": 1,
      "total_amount": 20000,
      **({} if version is None else {"version": version}),
      **columns,
    },
  )
  return file_id


async def _stored(session: AsyncSession, file_id: UUID) -> tuple[int, bool, UUID]:
  row = await session.execute(text("SELECT version, previous_not_approved_confirmed, user_id FROM salary_payment_files WHERE id = :id"), {"id": file_id})
  version, confirmed, user_id = row.one()
  return version, confirmed, user_id


async def _run_version(session: AsyncSession, run_id: UUID) -> int:
  return await scalar(session, "SELECT payment_file_version FROM salary_runs WHERE id = :id", id=run_id)


class TestSalaryPaymentFileVersions:
  async def test_starts_every_run_and_every_existing_shaped_file_at_version_1(self, session: AsyncSession) -> None:
    seeded, run_id = await _seed(session)
    assert await _run_version(session, run_id) == 1
    for version in (1, None):
      file_id = await _archive(session, seeded, run_id, version)
      assert await _stored(session, file_id) == (1, False, seeded.user_id)
    assert await _run_version(session, run_id) == 1

  async def test_raises_the_run_by_one_when_a_member_archives_a_confirmed_new_version_and_records_it(self, session: AsyncSession) -> None:
    seeded, run_id = await _seed(session)
    async with company_scope(session, seeded.user_id, seeded.company_id):
      await _archive(session, seeded, run_id, 1)
      file_id = await _archive(session, seeded, run_id, 2, previous_not_approved_confirmed=True)
      assert await _stored(session, file_id) == (2, True, seeded.user_id)
      # A re-download of the new version afterwards: same version, no confirmation.
      await _archive(session, seeded, run_id, 2)
      assert await _run_version(session, run_id) == 2

  async def test_refuses_a_new_version_without_the_confirmation_and_the_run_stays_where_it_was(self, session: AsyncSession) -> None:
    seeded, run_id = await _seed(session)
    async with refused(session, NEEDS_CONFIRMATION):
      await _archive(session, seeded, run_id, 2)
    assert await _run_version(session, run_id) == 1

  async def test_refuses_skipping_a_version_and_going_back_to_an_old_one(self, session: AsyncSession) -> None:
    seeded, run_id = await _seed(session)
    async with refused(session, NOT_NEXT):
      await _archive(session, seeded, run_id, 3, previous_not_approved_confirmed=True)
    await _archive(session, seeded, run_id, 2, previous_not_approved_confirmed=True)
    async with refused(session, NOT_NEXT):
      await _archive(session, seeded, run_id, 1)
    assert await _run_version(session, run_id) == 2

  async def test_keeps_bankgirot_lb_files_at_version_1_whatever_the_run_is_at(self, session: AsyncSession) -> None:
    seeded, run_id = await _seed(session)
    await _archive(session, seeded, run_id, 2, previous_not_approved_confirmed=True)

    await _archive(session, seeded, run_id, 1, file_format="bg_lb")
    async with refused(session, ONLY_PAIN001):
      await _archive(session, seeded, run_id, 2, file_format="bg_lb")
    async with refused(session, ONLY_PAIN001):
      await _archive(session, seeded, run_id, 1, file_format="bg_lb", previous_not_approved_confirmed=True)
    assert await _run_version(session, run_id) == 2

  async def test_refuses_moving_the_runs_version_by_hand_for_the_superuser_and_a_member_alike(self, session: AsyncSession) -> None:
    seeded, run_id = await _seed(session)
    async with refused(session, BY_HAND):
      await session.execute(text("UPDATE salary_runs SET payment_file_version = 2 WHERE id = :id"), {"id": run_id})
    async with company_scope(session, seeded.user_id, seeded.company_id):
      async with refused(session, BY_HAND):
        await session.execute(update(SalaryRun).where(SalaryRun.id == run_id).values(payment_file_version=2))

    async with refused(session, "starts at payment file version 1"):
      await insert_salary_run(session, seeded.company_id, seeded.user_id, period_month=11, payment_date=date(2026, 11, 25), payment_file_version=2)
    assert await _run_version(session, run_id) == 1

  async def test_refuses_a_new_version_filed_against_another_companys_run(self, session: AsyncSession) -> None:
    a, _ = await _seed(session)
    _, other_run_id = await _seed(session)
    async with refused(session, "does not belong to company"):
      await _archive(session, a, other_run_id, 2, previous_not_approved_confirmed=True)
    assert await _run_version(session, other_run_id) == 1
