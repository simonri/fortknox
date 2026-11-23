"""Port of src/lib/salary/payslips/__tests__/links.test.ts (11 cases): the payslip token primitives and the link
lifecycle (resolve, rotate, revoke).

The TS hand-rolled Supabase chains; here each case runs on real salary_payslip_links rows. "Without touching the
database" is the table renamed away with the answer still coming back, the upsert's conflict target is a second
rotate replacing the row in place, and a failed upsert is the table refusing the write.
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.salary.payslips.links import (
  PayslipLinkError,
  generate_payslip_token,
  hash_payslip_token,
  is_valid_payslip_token_format,
  resolve_payslip_token,
  revoke_links_for_run,
  rotate_link_for_employee,
)
from api.tests.salary.conftest import insert_employee, insert_row, insert_run, refuse, rename_table
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

VALID = "A" * 43


class TestPayslipTokenPrimitives:
  def test_generates_a_43_char_base64url_token_whose_hash_matches_hash_payslip_token(self) -> None:
    token, token_hash = generate_payslip_token()
    assert is_valid_payslip_token_format(token) is True
    assert len(token) == 43
    assert token_hash == hash_payslip_token(token)
    assert re.fullmatch(r"[0-9a-f]{64}", token_hash)

  def test_generates_unique_tokens(self) -> None:
    a, b = generate_payslip_token(), generate_payslip_token()
    assert a[0] != b[0]
    assert a[1] != b[1]

  def test_rejects_malformed_token_formats(self) -> None:
    assert is_valid_payslip_token_format("") is False
    assert is_valid_payslip_token_format("short") is False
    assert is_valid_payslip_token_format("a" * 44) is False
    assert is_valid_payslip_token_format("!" * 43) is False
    # Path traversal / injection shapes never reach the DB.
    assert is_valid_payslip_token_format("../" * 14 + "x") is False


async def run_and_employee(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
  return await insert_run(session, company, user.id, status="approved"), await insert_employee(session, company, user.id)


async def insert_link(session: AsyncSession, company: UUID, user: User, run_id: UUID, employee_id: UUID, **values: Any) -> UUID:
  return await insert_row(
    session,
    "salary_payslip_links",
    {
      "company_id": company,
      "salary_run_id": run_id,
      "employee_id": employee_id,
      "user_id": user.id,
      "token_hash": hash_payslip_token(VALID),
      "expires_at": datetime.now(UTC) + timedelta(days=1),
      **values,
    },
  )


async def link_row(session: AsyncSession, link_id: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM salary_payslip_links WHERE id = :id"), {"id": link_id})).mappings().one())


@pytest.mark.asyncio
class TestResolvePayslipToken:
  async def test_rejects_invalid_format_without_touching_the_database(self, session: AsyncSession) -> None:
    await rename_table(session, "salary_payslip_links")
    result = await resolve_payslip_token(session, "not-a-token")
    assert (result.ok, result.reason) == (False, "invalid_format")

  async def test_returns_not_found_for_an_unknown_token(self, session: AsyncSession) -> None:
    result = await resolve_payslip_token(session, VALID)
    assert (result.ok, result.reason) == (False, "not_found")

  async def test_returns_revoked_before_expired_for_a_revoked_link(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, employee_id = await run_and_employee(session, company, user)
    link_id = await insert_link(
      session,
      company,
      user,
      run_id,
      employee_id,
      revoked_at=datetime(2026, 1, 1, tzinfo=UTC),
      expires_at=datetime(2020, 1, 1, tzinfo=UTC),
    )
    result = await resolve_payslip_token(session, VALID)
    assert (result.ok, result.reason) == (False, "revoked")
    row = await link_row(session, link_id)
    assert row["access_count"] == 0
    assert row["last_accessed_at"] is None

  async def test_returns_expired_for_a_past_expires_at(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, employee_id = await run_and_employee(session, company, user)
    await insert_link(session, company, user, run_id, employee_id, expires_at=datetime(2020, 1, 1, tzinfo=UTC))
    result = await resolve_payslip_token(session, VALID)
    assert (result.ok, result.reason) == (False, "expired")

  async def test_resolves_a_live_link_and_bumps_access_tracking(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, employee_id = await run_and_employee(session, company, user)
    link_id = await insert_link(session, company, user, run_id, employee_id, expires_at=datetime.now(UTC) + timedelta(minutes=1), access_count=3)
    result = await resolve_payslip_token(session, VALID)
    assert result.ok is True
    assert result.link is not None and result.link["id"] == str(link_id)
    row = await link_row(session, link_id)
    assert row["access_count"] == 4
    assert row["last_accessed_at"] is not None


@pytest.mark.asyncio
class TestRotateLinkForEmployee:
  async def test_upserts_a_fresh_hash_with_cleared_revocation_and_returns_the_raw_token(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, employee_id = await run_and_employee(session, company, user)
    # A revoked link for the same (salary_run_id, employee_id): the upsert's conflict target replaces it in place.
    link_id = await insert_link(session, company, user, run_id, employee_id, revoked_at=datetime.now(UTC))

    token = await rotate_link_for_employee(session, company_id=company, salary_run_id=run_id, employee_id=employee_id, user_id=user.id)

    assert is_valid_payslip_token_format(token) is True
    rows = (await session.execute(text("SELECT * FROM salary_payslip_links WHERE salary_run_id = :r"), {"r": run_id})).mappings().all()
    assert len(rows) == 1
    row = dict(rows[0])
    assert row["id"] == link_id
    assert row["token_hash"] == hash_payslip_token(token)
    assert row["revoked_at"] is None
    assert row["expires_at"] > datetime.now(UTC)
    # The raw token must never be part of the persisted row.
    assert token not in [str(v) for v in row.values()]

  async def test_throws_when_the_upsert_fails(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, employee_id = await run_and_employee(session, company, user)
    await refuse(session, "salary_payslip_links")
    with pytest.raises(PayslipLinkError, match="boom"):
      await rotate_link_for_employee(session, company_id=company, salary_run_id=run_id, employee_id=employee_id, user_id=user.id)


@pytest.mark.asyncio
class TestRevokeLinksForRun:
  async def test_stamps_revoked_at_only_on_live_links_for_the_run(self, session: AsyncSession, user: User, company: UUID) -> None:
    run_id, employee_id = await run_and_employee(session, company, user)
    second_employee = await insert_employee(session, company, user.id, personnummer="190203050000")
    other_run = await insert_run(session, company, user.id, period_month=8, status="approved")
    earlier = datetime(2026, 1, 1, tzinfo=UTC)
    live = await insert_link(session, company, user, run_id, employee_id)
    already_revoked = await insert_link(session, company, user, run_id, second_employee, token_hash="b" * 64, revoked_at=earlier)
    other = await insert_link(session, company, user, other_run, employee_id, token_hash="c" * 64)

    await revoke_links_for_run(session, run_id)

    assert (await link_row(session, live))["revoked_at"] is not None
    assert (await link_row(session, already_revoked))["revoked_at"] == earlier
    assert (await link_row(session, other))["revoked_at"] is None
