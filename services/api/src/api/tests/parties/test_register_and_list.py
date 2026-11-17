"""Ports of src/lib/parties/__tests__/register.test.ts (5 cases) and list.test.ts (10 cases), the lib tests of
register.ts and list.ts, ported early by parties.api.01.

The getDossier cases queued Supabase answers; here the rows are real (a survivor the company cannot see stands in for
"survivor lookup: absent"). compose_counterparts orders names with the ICU Swedish collation, ranked by the test
session (api.parties.collation).
"""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from api.models.user import User
from api.parties import register as register_module
from api.parties.collation import sv_key
from api.parties.list import alias_key_of, bank_stats_by_key, compose_counterparts
from api.parties.register import default_roles, get_dossier
from api.tests.parties.conftest import insert_party
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestGetDossier:
  async def test_hides_a_dismissed_archived_party_like_the_register_does(self, session: AsyncSession, company: Any, user: User) -> None:
    party = await insert_party(session, company, user.id, display_name="Loopia AB", status="suggested", archived_at=datetime(2026, 9, 3, 10, tzinfo=UTC))
    assert await get_dossier(session, company, str(party)) is None

  async def test_follows_a_merged_party_to_its_survivor(self, session: AsyncSession, company: Any, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    # merged_into must point at a party of the same company, so the survivor's lookup that ends the walk is a
    # dismissed survivor's (the TS queued an absent row); either way the walk stops after the second parties read.
    survivor = await insert_party(session, company, user.id, display_name="Loopia AB", archived_at=datetime(2026, 9, 3, 10, tzinfo=UTC))
    party = await insert_party(session, company, user.id, display_name="Loopia", merged_into=survivor, archived_at=datetime(2026, 9, 3, 10, tzinfo=UTC))
    calls: list[str] = []
    real = register_module.rpc.canonical_party_id

    async def canonical(s: AsyncSession, party_id: Any) -> Any:
      calls.append(str(party_id))
      return await real(s, party_id)

    monkeypatch.setattr(register_module.rpc, "canonical_party_id", canonical)
    assert await get_dossier(session, company, str(party)) is None
    assert calls == [str(party)]

  async def test_returns_null_for_an_unknown_id_without_touching_anything_else(self, session: AsyncSession, company: Any) -> None:
    assert await get_dossier(session, company, str(uuid4())) is None


def stats(**over: Any) -> dict[str, Any]:
  return {
    "occurrences": 3,
    "expenseSek": 0,
    "revenueSek": 0,
    "firstSeen": None,
    "lastSeen": None,
    "cadenceDays": None,
    "rhythm": None,
    "dominantAccount": None,
    "dominantAccountName": None,
    "dominantShare": None,
    "variants": [],
    **over,
  }


class TestDefaultRoles:
  async def test_reads_the_ledger_side(self) -> None:
    assert default_roles(stats(expenseSek=1000)) == ["supplier"]
    assert default_roles(stats(revenueSek=1000)) == ["customer"]
    assert default_roles(stats(expenseSek=10, revenueSek=10)) == ["supplier", "customer"]

  async def test_falls_back_to_the_dominant_account_then_to_supplier(self) -> None:
    assert default_roles(stats(dominantAccount="3011")) == ["customer"]
    assert default_roles(stats(dominantAccount="6212")) == ["supplier"]
    assert default_roles(None) == ["supplier"]


def party(**over: Any) -> dict[str, Any]:
  return {
    "orgNumber": None,
    "kind": "company",
    "status": "confirmed",
    "roles": {"customerId": None, "supplierId": None},
    "stats": None,
    "invoiceCount": 0,
    "reason": None,
    "similar": [],
    "defaultRoles": ["supplier"],
    "createdAt": "2026-01-01",
    "country": None,
    **over,
  }


def alias(**over: Any) -> dict[str, Any]:
  return {"party_id": None, "display_name": None, "kind": "merchant", "rail": None, "country": None, "what": None, "band": "link", "source": "model", **over}


def tx(amount: float, date: str, original: str, amount_sek: float | None = None, description: str | None = None) -> dict[str, Any]:
  return {"amount": amount, "amount_sek": amount_sek, "date": date, "original_description": original, "description": description, "merchant_name": None}


def matches(row: dict[str, Any], expected: dict[str, Any]) -> bool:
  return all(row.get(k) == v for k, v in expected.items())


async def compose(session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
  names = [p["displayName"] for p in kwargs.get("parties", [])] + [a["display_name"] for a in kwargs.get("aliases", []) if a.get("display_name")]
  return compose_counterparts(rank=await sv_key([*names, "Anthropic", "Kontorsplatser"], session), **kwargs)


class TestBankStatsByKey:
  async def test_keys_transactions_by_the_template_key_and_splits_money_in_and_out(self) -> None:
    out = bank_stats_by_key(
      [
        tx(-200, "2026-08-01", "ANTHROPIC* CLAUDE SUB"),
        tx(-220, "2026-09-01", "ANTHROPIC* CLAUDE SUB", amount_sek=-220, description="renamed"),
        tx(5000, "2026-07-01", "Stripe-betalning Erik"),
      ]
    )
    key = alias_key_of({"original_description": "ANTHROPIC* CLAUDE SUB", "description": None, "merchant_name": None})
    assert out[key].to_dict() == {"count": 2, "inSek": 0, "outSek": 420, "lastSeen": "2026-09-01"}


ANTHROPIC_KEY = alias_key_of({"original_description": "ANTHROPIC* CLAUDE SUB", "description": None, "merchant_name": None})
SQSP_KEY = alias_key_of({"original_description": "SQSP  WORKSP", "description": None, "merchant_name": None})
LON_KEY = alias_key_of({"original_description": "Lön Jakob", "description": None, "merchant_name": None})


def bank() -> Any:
  return bank_stats_by_key(
    [
      tx(-200, "2026-08-01", "ANTHROPIC* CLAUDE SUB"),
      tx(-92, "2026-08-02", "SQSP  WORKSP"),
      tx(-20000, "2026-08-25", "Lön Jakob"),
      tx(-55, "2026-08-26", "UNREAD STRING"),
    ]
  )


class TestComposeCounterparts:
  async def test_shows_a_suggestion_by_its_company_name_and_carries_the_ledger_reason(self, session: AsyncSession) -> None:
    out = await compose(session, parties=[party(id="p9", displayName="Kontorsplatser j", status="suggested", reason={"occurrences": 3})], aliases=[], bank={})
    assert matches(out["rows"][0], {"name": "Kontorsplatser", "status": "suggested", "reason": {"occurrences": 3}, "source": None})

  async def test_gives_a_party_its_bank_money_when_aliases_point_at_it_and_the_ledger_money_otherwise(self, session: AsyncSession) -> None:
    visma_stats = stats(
      occurrences=3, expenseSek=900, firstSeen="2026-01-01", lastSeen="2026-06-01", dominantAccount="5420", dominantAccountName="Programvaror", dominantShare=1
    )
    out = await compose(
      session,
      parties=[party(id="p1", displayName="Anthropic", country="US"), party(id="p2", displayName="Visma Spcs AB", status="suggested", stats=visma_stats)],
      aliases=[alias(alias_key=ANTHROPIC_KEY, party_id="p1", display_name="Anthropic", what="AI-assistent (Claude), SaaS")],
      bank=bank(),
    )
    a = next(r for r in out["rows"] if r["id"] == "p1")
    assert matches(
      a, {"statsSource": "bank", "count": 1, "outSek": 200, "what": "AI-assistent (Claude), SaaS", "status": "confirmed", "aliasKeys": [ANTHROPIC_KEY]}
    )
    v = next(r for r in out["rows"] if r["id"] == "p2")
    # A suggestion that names a legal entity keeps that name: Visma Spcs AB and Visma Solutions Oy are two companies.
    assert matches(
      v, {"statsSource": "ledger", "count": 3, "outSek": 900, "account": "5420", "status": "suggested", "what": "Ekonomiprogram, SaaS", "name": "Visma Spcs AB"}
    )
    assert a["name"] == "Anthropic"
    # The register comes first: the confirmed counterpart outranks a larger suggestion.
    assert [r["id"] for r in out["rows"]] == ["p1", "p2"]

  async def test_lists_a_reading_without_a_party_as_its_own_row_and_keeps_unnamed_spend_off_the_list(self, session: AsyncSession) -> None:
    out = await compose(
      session,
      parties=[],
      aliases=[
        alias(alias_key=SQSP_KEY, display_name="Squarespace", band="tentative", what="Webbplatsbyggare"),
        alias(alias_key=LON_KEY, display_name=None, kind="payroll", band="nil"),
      ],
      bank=bank(),
    )
    assert len(out["rows"]) == 1
    assert matches(
      out["rows"][0], {"id": f"alias:{SQSP_KEY}", "name": "Squarespace", "status": "tentative", "outSek": 92, "partyId": None, "defaultRoles": ["supplier"]}
    )
    # The salary line, the Anthropic string nobody has read here, and the unread string.
    assert out["counts"]["unnamedTransactions"] == 3
    assert matches(out["counts"], {"total": 1, "tentative": 1})

  async def test_folds_a_reading_with_a_partys_name_into_that_party(self, session: AsyncSession) -> None:
    out = await compose(
      session, parties=[party(id="p1", displayName="Squarespace")], aliases=[alias(alias_key=SQSP_KEY, display_name="Squarespace")], bank=bank()
    )
    assert len(out["rows"]) == 1
    assert matches(out["rows"][0], {"id": "p1", "outSek": 92, "aliasKeys": [SQSP_KEY], "statsSource": "bank"})

  async def test_filters_by_name_org_number_or_what_they_sell(self, session: AsyncSession) -> None:
    out = await compose(
      session,
      parties=[party(id="p1", displayName="Anthropic"), party(id="p2", displayName="Visma Spcs AB", orgNumber="556252-9155")],
      aliases=[],
      bank={},
      q="556252",
    )
    assert [r["id"] for r in out["rows"]] == ["p2"]
    assert out["counts"]["total"] == 2


def money_stats(expense: int) -> dict[str, Any]:
  return {
    "expenseSek": expense,
    "revenueSek": 0,
    "count": 1,
    "lastSeen": "2026-09-01",
    "account": "6570",
    "accountName": "Bankavgifter",
    "dominantAccountName": "Bankavgifter",
    "rhythm": None,
    "occurrences": 1,
  }


class TestRegisterBeforeReadings:
  async def test_puts_confirmed_counterparts_first_however_small_and_sorts_by_money_inside_each_group(self, session: AsyncSession) -> None:
    out = await compose(
      session,
      parties=[
        party(id="big", displayName="Stor nyhet", status="suggested", stats=money_stats(900_000)),
        party(id="small", displayName="Liten leverantör", stats=money_stats(500)),
        party(id="mid", displayName="Mellanleverantör", stats=money_stats(9_000)),
        party(id="newer", displayName="Mindre nyhet", status="suggested", stats=money_stats(100)),
      ],
      aliases=[],
      bank={},
    )
    assert [r["name"] for r in out["rows"]] == ["Mellanleverantör", "Liten leverantör", "Stor nyhet", "Mindre nyhet"]
    assert matches(out["counts"], {"confirmed": 2, "suggested": 2})

  async def test_leaves_a_register_of_only_confirmed_counterparts_in_money_order(self, session: AsyncSession) -> None:
    out = await compose(
      session, parties=[party(id="a", displayName="A", stats=money_stats(100)), party(id="b", displayName="B", stats=money_stats(700))], aliases=[], bank={}
    )
    assert [r["name"] for r in out["rows"]] == ["B", "A"]


class TestBrandNamesAFragment:
  async def test_gives_a_head_of_text_fragment_the_brand_behind_it(self, session: AsyncSession) -> None:
    out = await compose(session, parties=[party(id="p1", displayName="Claude", status="suggested")], aliases=[], bank={})
    assert out["rows"][0]["name"] == "Anthropic"

  async def test_keeps_a_legal_entity_apart_from_its_brand_so_two_entities_stay_two_rows_with_two_names(self, session: AsyncSession) -> None:
    out = await compose(
      session,
      parties=[party(id="us", displayName="Anthropic, PBC", status="suggested"), party(id="ie", displayName="Anthropic Ireland", status="suggested")],
      aliases=[],
      bank={},
    )
    assert sorted(r["name"] for r in out["rows"]) == ["Anthropic Ireland", "Anthropic, PBC"]
