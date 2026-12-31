"""Whose firm a sole trader's firm is (port of src/lib/company-lookup/__tests__/own-firm.test.ts)."""

from typing import Any

import pytest
from api.auth.bankid import hash_personal_number
from api.company_lookup.own_firm import is_own_personal_number, offerable_search_hits, own_company_roles, own_personal_number_hash
from api.models.user import User
from api.settings import settings
from api.tests.company_lookup.bankid_harness import link_identity
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

OWN = "198201022343"
OWN_HASH = hash_personal_number(OWN)
OTHER_A = "8201011239"
OTHER_B = "0201011236"


def role(registration_number: str, legal_entity_type: str, legal_name: str = "Anna Andersson") -> dict[str, Any]:
  return {
    "companyId": 1,
    "companyRegistrationNumber": registration_number,
    "legalName": legal_name,
    "legalEntityType": legal_entity_type,
    "positionTypes": ["IN"],
    "positionDescriptions": ["Innehavare"],
    "positionStart": "2024-01-01",
    "positionEnd": None,
    "companyStatus": "",
  }


class TestOwnCompanyRoles:
  def test_keeps_only_the_sole_trader_firm_whose_number_is_the_bankid_personnummer(self) -> None:
    roles = [role(number, "Enskild näringsidkare") for number in ("1982010112390001", "1982010223430001", "2002010112360001")]
    assert [r["companyRegistrationNumber"] for r in own_company_roles(roles, OWN)] == ["1982010223430001"]

  def test_keeps_every_role_in_a_juridisk_person_whatever_the_name(self) -> None:
    roles = [
      role("5560360793", "Aktiebolag", "Exempel AB"),
      role("9166723958", "Kommanditbolag", "Exempel KB"),
      # TIC's 14-digit form for an ideell förening that runs a business.
      role("80240012340001", "Ideell förening som bedriver näring", "Exempelföreningen"),
    ]
    assert own_company_roles(roles, OWN) == roles

  def test_drops_another_persons_sole_trader_firm_even_when_the_role_is_a_prokura(self) -> None:
    assert own_company_roles([{**role("1982010112390001", "Enskild näringsidkare"), "positionTypes": ["PO"]}], OWN) == []

  def test_drops_a_role_whose_form_says_sole_trader_but_whose_number_proves_nothing(self) -> None:
    assert own_company_roles([role("", "Enskild näringsidkare")], OWN) == []

  def test_accepts_the_bankid_personnummer_in_its_10_digit_form_too(self) -> None:
    assert len(own_company_roles([role("1982010223430001", "Enskild näringsidkare")], OWN[2:])) == 1


class TestIsOwnPersonalNumber:
  @pytest.mark.parametrize("number", ["8201022343", "820102-2343", "198201022343", "1982010223430001"])
  def test_matches_the_10_12_and_16_digit_forms(self, number: str) -> None:
    assert is_own_personal_number(number, OWN_HASH) is True

  @pytest.mark.parametrize(("number", "own_hash"), [(OTHER_A, OWN_HASH), ("8201022343", None), ("", OWN_HASH), (None, OWN_HASH)])
  def test_is_false_for_another_number_a_missing_hash_or_a_non_number(self, number: str | None, own_hash: str | None) -> None:
    assert is_own_personal_number(number, own_hash) is False


def offered(hits: list[tuple[str, str | None]], own_hash: str | None) -> list[str]:
  return [number for number, _form in offerable_search_hits(hits, lambda hit: hit, own_hash)]


class TestOfferableSearchHits:
  SAME_NAME: list[tuple[str, str | None]] = [(OTHER_A, "EF"), ("8201022343", "EF"), (OTHER_B, "EF"), ("5560360793", "AB")]

  def test_offers_only_the_own_sole_trader_firm_plus_juridiska_personer(self) -> None:
    assert offered(self.SAME_NAME, OWN_HASH) == ["8201022343", "5560360793"]

  def test_offers_no_sole_trader_by_name_without_a_verified_personnummer(self) -> None:
    assert offered(self.SAME_NAME, None) == ["5560360793"]

  @pytest.mark.parametrize("form", [None, "AB"])
  def test_treats_a_person_shaped_number_as_a_sole_trader_whatever_the_form(self, form: str | None) -> None:
    assert offered([(OTHER_A, form)], OWN_HASH) == []

  def test_leaves_the_order_of_the_remaining_hits_alone(self) -> None:
    assert offered([("5566778899", "AB"), ("8201022343", "EF"), ("5560360793", "AB")], OWN_HASH) == ["5566778899", "8201022343", "5560360793"]


@pytest.mark.asyncio
class TestOwnPersonalNumberHash:
  @pytest.fixture(autouse=True)
  def key(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "a" * 64)

  async def test_returns_the_hash_of_the_users_proven_link(self, session: AsyncSession, user: User, other_user: User) -> None:
    await link_identity(session, user.id, OWN, verified=True)
    assert await own_personal_number_hash(session, user.id) == OWN_HASH
    assert await own_personal_number_hash(session, other_user.id) is None

  async def test_returns_none_for_a_pending_link(self, session: AsyncSession, user: User) -> None:
    await link_identity(session, user.id, OWN, verified=False)
    assert await own_personal_number_hash(session, user.id) is None

  async def test_returns_none_for_a_read_error(self, session: AsyncSession, user: User) -> None:
    await link_identity(session, user.id, OWN, verified=True)
    await session.execute(text("ALTER TABLE bankid_identities RENAME COLUMN email_verified_at TO gone"))
    assert await own_personal_number_hash(session, user.id) is None
