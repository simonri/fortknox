"""Port of tests/pg/arsredovisning-bankid-signing.pg.test.ts (migration 20261025200200): 'bankid' on a signature slot is the
evidence of a recorded signing, never one typed by hand, and the staged MCP door's pending type is accepted."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.tests.annual_report.versions import ReportVersions
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _sign(session: AsyncSession, slot_id: UUID, method: str, reference: str, data: dict[str, Any] | None = None) -> None:
  await session.execute(
    text("""
      UPDATE arsredovisning_signature_requests
      SET status = 'signed', signed_at = now(), signing_method = :method, evidence_reference = :reference, evidence_recorded_at = now(),
          bankid_signature_data = CAST(:data AS jsonb)
      WHERE id = :id
    """),
    {"id": slot_id, "method": method, "reference": reference, "data": None if data is None else json.dumps(data)},
  )


async def _signed_with(session: AsyncSession, slot_id: UUID) -> str | None:
  method: str | None = await scalar(session, "SELECT signing_method FROM arsredovisning_signature_requests WHERE id = :id AND status = 'signed'", id=slot_id)
  return method


@pytest_asyncio.fixture
async def slot_id(session: AsyncSession) -> UUID:
  """A board member's pending slot on a version locked for signing."""
  reported = ReportVersions(session, await seed_company(session))
  return await reported.slot(await reported.add())


async def test_refuses_a_bankid_slot_without_the_signing_request_behind_it_also_with_null_data(session: AsyncSession, slot_id: UUID) -> None:
  for data in (None, {"given_name": "Anna"}):
    async with refused(session, "arsredovisning_signature_bankid_is_recorded_signing"):
      await _sign(session, slot_id, "bankid", "receipt:typed-by-hand", data)
  assert await _signed_with(session, slot_id) is None


async def test_takes_bankid_evidence_that_names_the_signing_request_and_signer(session: AsyncSession, slot_id: UUID) -> None:
  request, signer = str(uuid4()), str(uuid4())
  await _sign(session, slot_id, "bankid", f"receipt:signing/{request}/{signer}", {"signing_request_id": request, "signing_signer_id": signer})
  assert await _signed_with(session, slot_id) == "bankid"


async def test_leaves_the_other_methods_as_they_were(session: AsyncSession, slot_id: UUID) -> None:
  await _sign(session, slot_id, "advanced_e_signature", "document:abc")
  assert await _signed_with(session, slot_id) == "advanced_e_signature"


async def test_accepts_request_arsredovisning_signatures_as_a_pending_operation_type(session: AsyncSession) -> None:
  seed = await seed_company(session)
  staged = """
    INSERT INTO pending_operations (user_id, company_id, operation_type, title) VALUES (:u, :c, 'request_arsredovisning_signatures', 'pg') RETURNING id
  """
  assert await scalar(session, staged, u=seed.user_id, c=seed.company_id)
