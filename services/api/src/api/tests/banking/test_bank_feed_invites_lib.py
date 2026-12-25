"""Port of src/lib/bank-feed/__tests__/invites.test.ts (13): the signatory link (api.transactions.bank_feed_invites), against
real rows. The brand URL is faked, as in the TS."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.mailer import brand_sender
from api.models.user import User
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.conftest import insert_bank_connection, refuse
from api.tests.banking.test_koppla_routes import insert_link
from api.tests.tenancy.conftest import make_company, new_team
from api.transactions.bank_feed_invites import (
  BANK_CONNECT_INVITE_TTL_DAYS,
  CONSUMED_INVITE_GRACE_MS,
  create_signatory_link,
  describe_invite,
  generate_invite_token,
  hash_invite_token,
  is_valid_invite_token_format,
  resolve_invite_token,
  signatory_link_url,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

GRACE = timedelta(milliseconds=CONSUMED_INVITE_GRACE_MS)


@pytest.fixture(autouse=True)
def _brand(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(brand_sender, "get_base_url_for_company", AsyncSpy("https://byra.example.se/"))


async def links(session: AsyncSession) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM bank_connect_invites"))).mappings()]


class TestTheSignatoryToken:
  def test_is_32_random_bytes_as_43_base64url_characters_stored_as_its_sha256(self) -> None:
    token, digest = generate_invite_token()
    assert is_valid_invite_token_format(token) is True
    assert digest == hash_invite_token(token)
    assert len(digest) == 64
    assert set(digest) <= set("0123456789abcdef")
    assert generate_invite_token()[0] != token

  @pytest.mark.parametrize("token", ["", "a" * 42, "a" * 44, "a" * 42 + "/"])
  def test_refuses_anything_but_the_43_character_shape(self, token: str) -> None:
    assert is_valid_invite_token_format(token) is False

  def test_builds_the_url_under_koppla_on_the_companys_base(self) -> None:
    assert signatory_link_url("https://app.accounted.se", "tok") == "https://app.accounted.se/koppla/tok"
    assert signatory_link_url("https://byra.example.se/", "tok") == "https://byra.example.se/koppla/tok"


@pytest.mark.asyncio
class TestCreateSignatoryLink:
  async def test_stores_the_hash_never_the_token_with_a_7_day_expiry_and_answers_the_brand_url(self, session: AsyncSession, company: UUID, user: User) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    outcome = await create_signatory_link(
      session, company_id=company, created_by=user.id, bic="swedsess", offer_payments=True, recipient_email=" Anna@Example.se ", now=now
    )
    assert outcome.ok is True
    assert outcome.data is not None
    token = outcome.data["token"]
    assert outcome.data["url"] == f"https://byra.example.se/koppla/{token}"
    expires = now + timedelta(days=BANK_CONNECT_INVITE_TTL_DAYS)
    assert outcome.data["expires_at"] == expires.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    [stored] = await links(session)
    assert {k: stored[k] for k in ("company_id", "created_by", "bic", "offer_payments", "recipient_email", "replace_connection_id", "expires_at")} == {
      "company_id": company,
      "created_by": user.id,
      "bic": "SWEDSESS",
      "offer_payments": True,
      "recipient_email": "anna@example.se",
      "replace_connection_id": None,
      "expires_at": expires,
    }
    assert stored["token_hash"] == hash_invite_token(token)
    assert token not in json.dumps(stored, default=str)

  async def test_refuses_a_connection_to_replace_that_is_not_the_companys_or_is_revoked(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await insert_bank_connection(session, await make_company(session, user, active=False), user.id)
    revoked = await insert_bank_connection(session, company, user.id, status="revoked")
    for replaced in (other, revoked):
      outcome = await create_signatory_link(session, company_id=company, created_by=user.id, replace_connection_id=str(replaced), offer_payments=False)
      assert (outcome.ok, outcome.code, outcome.details) == (False, "NOT_FOUND", {"field": "replace_connection_id"})
    assert await links(session) == []

  async def test_answers_internal_error_when_the_row_is_not_stored(self, session: AsyncSession, company: UUID, user: User) -> None:
    async with refuse(session, "bank_connect_invites", "INSERT"):
      outcome = await create_signatory_link(session, company_id=company, created_by=user.id, offer_payments=False)
    assert (outcome.ok, outcome.code) == (False, "INTERNAL_ERROR")


@pytest.mark.asyncio
class TestResolveInviteToken:
  async def test_refuses_a_malformed_token_without_a_read(self) -> None:
    session: Any = None
    resolved = await resolve_invite_token(session, "short")
    assert (resolved.ok, resolved.reason) == (False, "invalid_format")

  async def test_looks_the_row_up_by_hash_and_answers_it_while_it_is_live(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_link(session, company, user)
    token = await insert_link(session, company, user, bic="NDEASESS")
    resolved = await resolve_invite_token(session, token)
    assert resolved.ok is True
    assert resolved.invite is not None
    assert (resolved.invite["company_id"], resolved.invite["bic"]) == (str(company), "NDEASESS")

  async def test_answers_not_found_expired_and_consumed(self, session: AsyncSession, company: UUID, user: User) -> None:
    now = datetime.now(UTC)
    expired = await insert_link(session, company, user, created_at=now - timedelta(days=8), expires_at=now - timedelta(milliseconds=1))
    consumed = await insert_link(session, company, user, consumed_at=now)
    for token, reason in (("b" * 43, "not_found"), (expired, "expired"), (consumed, "consumed")):
      resolved = await resolve_invite_token(session, token)
      assert (resolved.ok, resolved.reason) == (False, reason)

  async def test_keeps_a_consumed_link_open_for_the_follow_up_calls_inside_the_grace_window_only(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    now = datetime.now(UTC)
    inside = await insert_link(session, company, user, consumed_at=now - GRACE + timedelta(minutes=1))
    outside = await insert_link(session, company, user, consumed_at=now - GRACE - timedelta(milliseconds=1))
    assert (await resolve_invite_token(session, inside, allow_consumed_within_ms=CONSUMED_INVITE_GRACE_MS, now=now)).ok is True
    assert (await resolve_invite_token(session, outside, allow_consumed_within_ms=CONSUMED_INVITE_GRACE_MS, now=now)).reason == "consumed"


@pytest.mark.asyncio
class TestDescribeInvite:
  async def test_names_the_company_the_byra_when_the_sender_acts_through_its_team_and_the_connection_being_replaced(
    self, session: AsyncSession, user: User
  ) -> None:
    team = await new_team(session, user, kind="byra", name="Byrån AB")
    company = await make_company(session, user, name="Bolaget AB", team_id=team)
    replaced = await insert_bank_connection(session, company, user.id, bank_name="Swedbank", bic="SWEDSESS")
    described = await describe_invite(session, {"company_id": company, "created_by": user.id, "replace_connection_id": replaced})
    assert (described.company_name, described.requester) == ("Bolaget AB", "Byrån AB")
    assert described.replaced == {"connection_id": str(replaced), "bank_name": "Swedbank", "bic": "SWEDSESS", "kind": "switch"}

  async def test_falls_back_to_the_companys_own_name_and_calls_an_open_payments_replacement_a_renewal(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user, name="Bolaget AB")
    replaced = await insert_bank_connection(session, company, user.id, bank_name="Nordea", bic="NDEASESS", aggregator="open_payments")
    described = await describe_invite(session, {"company_id": company, "created_by": user.id, "replace_connection_id": replaced})
    assert described.requester == "Bolaget AB"
    assert described.replaced is not None
    assert described.replaced["kind"] == "renew"

  async def test_names_the_company_not_the_senders_personal_team_when_the_company_sits_in_a_personal_team(self, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user, name="Bolaget AB", team_id=await new_team(session, user, name="Personal"))
    described = await describe_invite(session, {"company_id": company, "created_by": user.id, "replace_connection_id": None})
    assert described.requester == "Bolaget AB"
