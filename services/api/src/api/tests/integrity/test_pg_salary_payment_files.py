"""Port of tests/pg/salary-payment-files.pg.test.ts (20260919105035_salary_payment_files, 9 cases): the salary payment
file archive is WORM räkenskapsinformation (BFL 7 kap. 1 §). A company member archives a file and reads it back, nobody
updates or deletes a row (enforce_salary_payment_files_worm, kept SQL, raises for every caller), other companies' rows
stay invisible, a row never points at a run of another company, and the only sanctioned delete is sandbox teardown
(cleanup_sandbox_user). All cases run.

- The member's reads were RLS; they are the CompanyScoped hook (api.companies.scoping.company_scope), as in
  test_pg_company_inbound_domains.py. Fortknox has no RLS (PLAN 4.1 step 4).
- 'gives a company member no UPDATE or DELETE path through RLS either': with no UPDATE/DELETE policy the member's write
  matched 0 rows. Without RLS the member's write reaches the row and the WORM trigger refuses it, so the case asserts
  that refusal and the row unchanged: the same invariant, stated as the trigger states it.
- The cross-company insert was the insert policy's WITH CHECK. Here it is the CompanyScoped flush guard
  (CrossTenantWriteError), which refuses an ORM write of another company's row inside a company scope.
"""

import hashlib
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.salary import SalaryPaymentFile, SalaryPaymentFileCharset, SalaryPaymentFileContentType, SalaryPaymentFileFormat
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, refused, scalar
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

XML = '<?xml version="1.0" encoding="UTF-8"?><Document>lön</Document>'
XML_SHA = hashlib.sha256(XML.encode()).hexdigest()
XML_BYTES = len(XML.encode())
WORM = "cannot be modified or deleted"

INSERT_FILE = text("""
  INSERT INTO salary_payment_files (id, company_id, salary_run_id, user_id, format, filename, content_type, charset,
                                    content, sha256, byte_size, payment_date, employee_count, total_amount)
  VALUES (:id, :c, :run, :u, :format, :filename, :content_type, :charset, :content, :sha, :bytes, '2026-04-24', 1, 20000)
""")


async def _insert_run(session: AsyncSession, company_id: UUID, user_id: UUID, status: str = "approved") -> UUID:
  run_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
      VALUES (:id, :c, :u, 2026, 4, '2026-04-24', :s)
    """),
    {"id": run_id, "c": company_id, "u": user_id, "s": status},
  )
  return run_id


async def _seed(session: AsyncSession, name: str = "Test AB") -> dict[str, UUID]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name=name)
  await insert_company_member(session, company_id, user_id, "owner")
  return {"u": user_id, "c": company_id, "run": await _insert_run(session, company_id, user_id)}


async def _insert_file(session: AsyncSession, seed: Mapping[str, UUID], *, file_format: str = "pain001", sha256: str = XML_SHA) -> UUID:
  file_id = uuid4()
  pain = file_format == "pain001"
  await session.execute(
    INSERT_FILE,
    {
      **seed,
      "id": file_id,
      "format": file_format,
      "filename": "pain001_lon_2026-04.xml" if pain else "bg_lb_lon_2026-04.txt",
      "content_type": "application/xml" if pain else "text/plain",
      "charset": "utf-8" if pain else "iso-8859-1",
      "content": XML,
      "sha": sha256,
      "bytes": XML_BYTES,
    },
  )
  return file_id


async def _count(session: AsyncSession, *where: Any) -> int:
  return (await session.execute(select(func.count()).select_from(SalaryPaymentFile).where(*where))).scalar_one()


async def _stored(session: AsyncSession, file_id: UUID) -> dict[str, Any]:
  row = await session.execute(text("SELECT content, sha256 FROM salary_payment_files WHERE id = :id"), {"id": file_id})
  return dict(row.mappings().one())


class TestSalaryPaymentFiles:
  async def test_lets_a_company_member_archive_a_file_and_read_it_back(self, session: AsyncSession) -> None:
    seed = await _seed(session)
    async with company_scope(session, seed["u"], seed["c"]):
      file_id = await _insert_file(session, seed)
      rows = (
        await session.execute(
          select(
            SalaryPaymentFile.format,
            SalaryPaymentFile.charset,
            SalaryPaymentFile.sha256,
            SalaryPaymentFile.byte_size,
            SalaryPaymentFile.content,
            SalaryPaymentFile.user_id,
            SalaryPaymentFile.generated_at,
          ).where(SalaryPaymentFile.id == file_id)
        )
      ).all()
    assert len(rows) == 1
    row = rows[0]
    assert (row.format, row.charset, row.sha256, row.byte_size, row.content, row.user_id) == ("pain001", "utf-8", XML_SHA, XML_BYTES, XML, seed["u"])
    assert row.generated_at

  async def test_refuses_update_and_delete_even_for_the_superuser(self, session: AsyncSession) -> None:
    seed = await _seed(session)
    file_id = await _insert_file(session, seed)

    for statement, params in (
      ("UPDATE salary_payment_files SET content = 'tampered' WHERE id = :id", {}),
      ("UPDATE salary_payment_files SET sha256 = :sha WHERE id = :id", {"sha": "f" * 64}),
      ("DELETE FROM salary_payment_files WHERE id = :id", {}),
    ):
      async with refused(session, WORM):
        await session.execute(text(statement), {"id": file_id, **params})

    assert await _stored(session, file_id) == {"content": XML, "sha256": XML_SHA}

  async def test_gives_a_company_member_no_update_or_delete_path_either(self, session: AsyncSession) -> None:
    seed = await _seed(session)
    file_id = await _insert_file(session, seed)

    async with company_scope(session, seed["u"], seed["c"]):
      async with refused(session, WORM):
        await session.execute(update(SalaryPaymentFile).where(SalaryPaymentFile.id == file_id).values(content="tampered"))
      async with refused(session, WORM):
        await session.execute(delete(SalaryPaymentFile).where(SalaryPaymentFile.id == file_id))
      assert await _count(session, SalaryPaymentFile.id == file_id, SalaryPaymentFile.content == XML) == 1

  async def test_hides_other_companies_rows_and_refuses_a_cross_company_insert(self, session: AsyncSession) -> None:
    a = await _seed(session)
    b = await _seed(session)
    file_a = await _insert_file(session, a)

    async with company_scope(session, b["u"], b["c"]):
      assert await _count(session, SalaryPaymentFile.id == file_a) == 0
      assert await _count(session, SalaryPaymentFile.company_id == a["c"]) == 0
      with pytest.raises(CrossTenantWriteError):
        async with session.begin_nested():
          session.add(
            SalaryPaymentFile(
              company_id=a["c"],
              salary_run_id=a["run"],
              user_id=b["u"],
              format=SalaryPaymentFileFormat.PAIN001,
              filename="pain001_lon_2026-04.xml",
              content_type=SalaryPaymentFileContentType.APPLICATION_XML,
              charset=SalaryPaymentFileCharset.UTF_8,
              content=XML,
              sha256=XML_SHA,
              byte_size=XML_BYTES,
              payment_date=date(2026, 4, 24),
              employee_count=1,
              total_amount=Decimal(20000),
            )
          )
          await session.flush()

    async with company_scope(session, a["u"], a["c"]):
      assert await _count(session, SalaryPaymentFile.id == file_a) == 1
    assert await scalar(session, "SELECT count(*) FROM salary_payment_files WHERE company_id = :c", c=a["c"]) == 1

  async def test_refuses_a_row_whose_run_belongs_to_another_company_regardless_of_role(self, session: AsyncSession) -> None:
    a = await _seed(session)
    b = await _seed(session)
    async with refused(session, "does not belong to company"):
      await _insert_file(session, {**a, "run": b["run"]})
    assert await scalar(session, "SELECT count(*) FROM salary_payment_files WHERE company_id = :c", c=a["c"]) == 0

  async def test_validates_the_digest_format_and_charset_shape(self, session: AsyncSession) -> None:
    seed = await _seed(session)
    async with refused(session, "salary_payment_files_sha256_check"):
      await _insert_file(session, seed, sha256="not-a-digest")
    async with refused(session, "salary_payment_files_format_check"):
      await session.execute(
        text("""
          INSERT INTO salary_payment_files (company_id, salary_run_id, user_id, format, filename, content_type, charset,
                                            content, sha256, byte_size, payment_date, employee_count, total_amount)
          VALUES (:c, :run, :u, 'csv', 'x.csv', 'text/plain', 'utf-8', 'x', :sha, 1, '2026-04-24', 1, 1)
        """),
        {**seed, "sha": XML_SHA},
      )

  async def test_blocks_hard_deleting_the_author_while_the_archive_references_them(self, session: AsyncSession) -> None:
    seed = await _seed(session)
    await _insert_file(session, seed)
    async with refused(session) as refusal:
      await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": seed["u"]})
    assert refusal.sqlstate == "23503"

  async def test_blocks_deleting_a_run_that_has_an_archived_payment_file(self, session: AsyncSession) -> None:
    seed = await _seed(session)
    await _insert_file(session, seed)
    async with refused(session, "salary_payment_files_salary_run_id_fkey"):
      await session.execute(text("DELETE FROM salary_runs WHERE id = :id"), {"id": seed["run"]})

  async def test_purges_the_archive_during_sandbox_teardown_and_only_then(self, session: AsyncSession) -> None:
    seed = await _seed(session, name="Sandbox AB")
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, is_sandbox) VALUES (:c, :u, true)"),
      {"c": seed["c"], "u": seed["u"]},
    )
    file_id = await _insert_file(session, seed)

    # Plain deletes stay refused for a sandbox row too: the flag is what unlocks it, and only cleanup_sandbox_user sets
    # the flag.
    async with refused(session, WORM):
      await session.execute(text("DELETE FROM salary_payment_files WHERE id = :id"), {"id": file_id})

    await session.execute(text("SELECT cleanup_sandbox_user(:u)"), {"u": seed["u"]})

    assert await scalar(session, "SELECT count(*) FROM salary_payment_files WHERE id = :id", id=file_id) == 0
    counts = await session.execute(
      text("SELECT (SELECT count(*) FROM users WHERE id = :u) AS users, (SELECT count(*) FROM salary_runs WHERE id = :run) AS runs"), seed
    )
    assert dict(counts.mappings().one()) == {"users": 0, "runs": 0}
