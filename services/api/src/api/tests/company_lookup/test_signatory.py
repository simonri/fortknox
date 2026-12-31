"""Who signs for a company (port of src/lib/company-lookup/__tests__/signatory.test.ts), the proof over real BankID rows."""

import json
from typing import Any
from uuid import UUID

import pytest
from api.company_lookup.signatory import bankid_signatory_proof, holds_signatory_position
from api.models.user import User
from api.settings import settings
from api.tests.company_lookup.bankid_harness import link_identity
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ORG = "5560125790"
ELSEWHERE = "5569999990"


def role(*position_types: str, **overrides: Any) -> dict[str, Any]:
  return {"companyRegistrationNumber": ORG, "positionTypes": list(position_types), "positionDescriptions": [], "positionEnd": None, **overrides}


class TestHoldsSignatoryPosition:
  @pytest.mark.parametrize("code", ["LE", "OF", "VD", "EVD", "VVD", "EVVD", "EFT", "LI", "BO", "KP", " vd "])
  def test_counts(self, code: str) -> None:
    assert holds_signatory_position([role(code)], ORG) is True

  @pytest.mark.parametrize("code", ["SU", "REV", "REVH", "REVS", "KD", "DELG", "PO", "LS", "IN"])
  def test_does_not_count(self, code: str) -> None:
    assert holds_signatory_position([role(code)], ORG) is False

  def test_reads_the_org_number_in_any_written_form_on_either_side(self) -> None:
    assert holds_signatory_position([role("LE", companyRegistrationNumber="165560125790")], "556012-5790") is True

  @pytest.mark.parametrize(
    ("held", "signs"),
    [
      (role("LE", companyRegistrationNumber=ELSEWHERE), False),
      (role("LE", positionEnd="2025-06-30"), False),
      (role("LE", companyStatus="CompanyStruckOff"), False),
      (role("LI", companyStatus="LiquidationDecided"), True),
    ],
  )
  def test_counts_only_a_position_in_that_company_still_held_in_a_company_that_still_exists(self, held: dict[str, Any], signs: bool) -> None:
    assert holds_signatory_position([held], ORG) is signs

  @pytest.mark.parametrize(
    ("roles", "org_number"),
    [(None, ORG), ({"positionTypes": ["LE"]}, ORG), ([None, role("LE", companyRegistrationNumber=42)], ORG), ([role("LE")], "not a number")],
  )
  def test_reads_anything_that_is_not_a_list_of_roles_as_no_position(self, roles: Any, org_number: str) -> None:
    assert holds_signatory_position(roles, org_number) is False


@pytest.mark.asyncio
class TestBankIdSignatoryProof:
  @pytest.fixture(autouse=True)
  def key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "a" * 64)

  @staticmethod
  async def linked(session: AsyncSession, user_id: UUID, personal_number: str = "198201022343", *, verified: bool = True) -> None:
    await link_identity(session, user_id, personal_number, verified=verified)
    await session.execute(text("UPDATE bankid_identities SET linked_at = '2026-09-01T10:00:00Z' WHERE user_id = :u"), {"u": user_id})

  @staticmethod
  async def enriched(session: AsyncSession, user_id: UUID, position: str, month: int = 11) -> None:
    await session.execute(
      text("INSERT INTO bankid_enrichment (user_id, company_roles, updated_at) VALUES (:u, CAST(:r AS jsonb), make_timestamptz(2026, :m, 1, 10, 0, 0, 'UTC'))"),
      {"u": user_id, "r": json.dumps([role(position)]), "m": month},
    )

  async def test_is_proven_when_one_of_the_people_is_a_firmatecknare(self, session: AsyncSession, user: User, other_user: User) -> None:
    await self.linked(session, user.id)
    await self.linked(session, other_user.id, "198201011239")
    await self.enriched(session, user.id, "SU")
    await self.enriched(session, other_user.id, "VD")
    assert await bankid_signatory_proof(session, [str(user.id), str(other_user.id)], ORG) == "proven"

  async def test_is_not_signatory_when_the_register_was_read_and_lists_none_of_them(self, session: AsyncSession, user: User, other_user: User) -> None:
    await self.linked(session, user.id)
    await self.linked(session, other_user.id, "198201011239")
    await self.enriched(session, user.id, "SU")
    # Someone who was not asked about proves nothing.
    await self.enriched(session, other_user.id, "VD")
    assert await bankid_signatory_proof(session, [str(user.id)], ORG) == "not_signatory"

  async def test_is_no_bankid_without_an_identity_or_without_people(self, session: AsyncSession, user: User) -> None:
    await self.enriched(session, user.id, "LE")
    assert await bankid_signatory_proof(session, [str(user.id)], ORG) == "no_bankid"
    assert await bankid_signatory_proof(session, [], ORG) == "no_bankid"

  @pytest.mark.parametrize(("verified", "read_in", "proof"), [(False, 11, "no_bankid"), (True, 8, "no_bankid"), (True, 11, "proven"), (True, 9, "proven")])
  async def test_needs_a_proven_link_and_roles_read_since_it(self, session: AsyncSession, user: User, verified: bool, read_in: int, proof: str) -> None:
    await self.linked(session, user.id, verified=verified)
    await self.enriched(session, user.id, "LE", read_in)
    assert await bankid_signatory_proof(session, [str(user.id)], ORG) == proof

  @pytest.mark.parametrize(
    ("table", "column", "message"),
    [("bankid_identities", "linked_at", "bankid identity read failed"), ("bankid_enrichment", "company_roles", "bankid enrichment read failed")],
  )
  async def test_raises_when_a_read_fails(self, session: AsyncSession, user: User, table: str, column: str, message: str) -> None:
    await session.execute(text(f"ALTER TABLE {table} RENAME COLUMN {column} TO gone"))
    with pytest.raises(RuntimeError, match=message):
      await bankid_signatory_proof(session, [str(user.id)], ORG)
