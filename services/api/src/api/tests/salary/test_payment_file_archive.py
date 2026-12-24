"""listSalaryPaymentFiles (src/lib/salary/payment/payment-file-archive.ts), which had no test file in Accounted: the
archived payment files of a run behind the v1 route GET /salary-runs/{id}/payment-files and the MCP operation.

The archive rows are written by the real builder (build_salary_payment_file), so the listed row is the file that was
handed out. The v1 cursor codec (public_v1, lib/api/v1/pagination.ts) is a stub, faked with the TS behavior as in
test_list_runs.py.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.ops import sqlstate
from api.models.user import User
from api.public_v1 import service as public_v1
from api.salary.payment import build_payment_file
from api.salary.payment.payment_file_archive import list_salary_payment_files
from api.tests.documents.conftest import fake_while_stubbed
from api.tests.salary.conftest import insert_employee, insert_run, insert_run_employee, rename_table
from api.tests.salary.test_list_runs import _decode, _encode
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FILE_KEYS = [
  "payment_file_id",
  "format",
  "filename",
  "content_type",
  "charset",
  "sha256",
  "byte_size",
  "payment_date",
  "employee_count",
  "total_amount",
  "generated_at",
  "version",
  "previous_not_approved_confirmed",
  "content",
]


@pytest.fixture(autouse=True)
def cursor_codec(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, public_v1, "encode_default_cursor", _encode)
  fake_while_stubbed(monkeypatch, public_v1, "decode_default_cursor", _decode)


async def paid_run(session: AsyncSession, company: UUID, user: User, *, period_month: int = 4) -> UUID:
  await session.execute(
    text(
      "UPDATE company_settings SET company_name = 'Testbolaget AB', iban = 'SE4550000000058398257466', bic = 'HANDSESS', "
      + "bankgiro = '5050-1055' WHERE company_id = :c"
    ),
    {"c": company},
  )
  await session.execute(text("UPDATE companies SET org_number = '556000-0000' WHERE id = :c"), {"c": company})
  run_id = await insert_run(session, company, user.id, period_month=period_month, payment_date=f"2026-{period_month:02d}-24", status="approved")
  employee_id = await insert_employee(
    session,
    company,
    user.id,
    personnummer=f"1902030400{period_month:02d}",
    clearing_number="6000",
    bank_account_number="123456789",
    specification_number=period_month,
  )
  await insert_run_employee(session, company, run_id, employee_id, net_salary=20000.5, tax_withheld=6000)
  return run_id


async def generate(session: AsyncSession, company: UUID, user: User, run_id: UUID, file_format: str, at: datetime, **options: Any) -> dict[str, Any]:
  """A file archived by the real builder at `at` (its clock is set, since the WORM row can never be rewritten), so
  the newest-first order is observable inside one transaction."""
  with pytest.MonkeyPatch.context() as patch:
    patch.setattr(build_payment_file, "_now_iso", lambda: at.isoformat())
    result = await build_payment_file.build_salary_payment_file(
      session,
      company_id=company,
      run_id=str(run_id),
      user_id=user.id,
      file_format=file_format,  # type: ignore[arg-type]
      **options,
    )
  assert result["ok"] is True
  return result


BASE = datetime(2026, 4, 20, 8, 0, tzinfo=UTC)


class TestListSalaryPaymentFiles:
  async def test_answers_run_not_found_for_an_unknown_run_or_another_companys_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    other = await make_company(session, user, active=False)
    other_run = await insert_run(session, other, user.id)
    for run_id in (uuid4(), other_run):
      assert await list_salary_payment_files(session, company_id=company, salary_run_id=str(run_id), limit=10) == {"ok": False, "code": "RUN_NOT_FOUND"}

  async def test_answers_an_empty_list_for_a_run_with_no_file_yet(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await paid_run(session, company, user)
    assert await list_salary_payment_files(session, company_id=company, salary_run_id=str(run_id), limit=10) == {"ok": True, "nextCursor": None, "files": []}

  async def test_lists_the_archived_files_newest_first_exactly_as_generated(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await paid_run(session, company, user)
    older = await generate(session, company, user, run_id, "pain001", BASE)
    newer = await generate(session, company, user, run_id, "bg_lb", BASE + timedelta(hours=1))
    # Another run's file is never listed.
    await generate(session, company, user, await paid_run(session, company, user, period_month=5), "pain001", BASE + timedelta(hours=2))

    result = await list_salary_payment_files(session, company_id=company, salary_run_id=str(run_id), limit=10)

    assert result["ok"] is True and result["nextCursor"] is None
    assert [f["payment_file_id"] for f in result["files"]] == [newer["paymentFileId"], older["paymentFileId"]]
    first = result["files"][0]
    assert list(first) == FILE_KEYS
    assert (first["format"], first["filename"], first["content_type"], first["charset"]) == ("bg_lb", "bg_lb_lon_2026-04.txt", "text/plain", "iso-8859-1")
    assert (first["sha256"], first["byte_size"], first["content"]) == (newer["sha256"], newer["byteSize"], newer["content"])
    assert (first["payment_date"], first["employee_count"], first["total_amount"]) == ("2026-04-24", 1, 20000.5)
    assert first["generated_at"].startswith("2026-04-20T09:00:00")
    assert [(f["version"], f["previous_not_approved_confirmed"]) for f in result["files"]] == [(1, False), (1, False)]

  async def test_says_which_version_a_file_carries_and_that_the_earlier_one_was_confirmed_not_approved(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    """crm#1219."""
    run_id = await paid_run(session, company, user)
    await generate(session, company, user, run_id, "pain001", BASE)
    await generate(session, company, user, run_id, "pain001", BASE + timedelta(hours=1), new_version=True, confirm_previous_not_approved=True)
    await generate(session, company, user, run_id, "pain001", BASE + timedelta(hours=2))

    result = await list_salary_payment_files(session, company_id=company, salary_run_id=str(run_id), limit=10)

    assert [(f["version"], f["previous_not_approved_confirmed"]) for f in result["files"]] == [(2, False), (2, True), (1, False)]

  async def test_pages_with_a_strict_keyset_cursor_on_generated_at_and_id(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await paid_run(session, company, user)
    ids = [(await generate(session, company, user, run_id, "pain001", BASE + timedelta(hours=n)))["paymentFileId"] for n in range(3)]
    # Two files with the same clock: the larger id comes first, and a cursor on it continues with the smaller one.
    twins = [(await generate(session, company, user, run_id, "pain001", BASE))["paymentFileId"] for _ in range(2)]
    newest_first = [ids[2], ids[1], *sorted([ids[0], *twins], reverse=True)]

    first_page = await list_salary_payment_files(session, company_id=company, salary_run_id=str(run_id), limit=3)
    assert [f["payment_file_id"] for f in first_page["files"]] == newest_first[:3]
    last = first_page["files"][-1]
    assert first_page["nextCursor"] == public_v1.encode_default_cursor({"id": last["payment_file_id"], "created_at": last["generated_at"]})

    second_page = await list_salary_payment_files(session, company_id=company, salary_run_id=str(run_id), limit=3, cursor=first_page["nextCursor"])
    assert [f["payment_file_id"] for f in second_page["files"]] == newest_first[3:]
    assert second_page["nextCursor"] is None

  async def test_hands_database_errors_to_the_door(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id = await paid_run(session, company, user)
    await rename_table(session, "salary_payment_files")
    listed = await list_salary_payment_files(session, company_id=company, salary_run_id=str(run_id), limit=10)
    assert (listed["ok"], listed["code"], sqlstate(listed["cause"])) == (False, "DB_ERROR", "42P01")

    await rename_table(session, "salary_runs")
    run = await list_salary_payment_files(session, company_id=company, salary_run_id=str(run_id), limit=10)
    assert (run["ok"], run["code"], sqlstate(run["cause"])) == (False, "DB_ERROR", "42P01")
