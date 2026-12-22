"""Ports of the lib tests of register.ts and list.ts (src/lib/parties/__tests__), ported early by parties.api.01:
register.test.ts (9 cases), list.test.ts (10), list-paging.test.ts (2), register-bolaget-parties.test.ts (1),
register-counts.test.ts (1) and register-past-observed-cap.test.ts (2).

The getDossier cases queued Supabase answers; here the rows are real (a survivor the company cannot see stands in for
"survivor lookup: absent"). compose_counterparts orders names with the ICU Swedish collation, ranked by the test
session (api.parties.collation).
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.models.user import User
from api.parties import observed as observed_module
from api.parties import register as register_module
from api.parties.collation import sv_key
from api.parties.list import alias_key_of, bank_stats_by_key, compose_counterparts, get_counterpart_list
from api.parties.register import default_roles, get_dossier, get_register, period_start
from api.tests.parties.conftest import insert_customer, insert_party
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def observed_rpc(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
  """get_observed_parties_rpc answering from `rows` as the SQL does: the top min(limit, 1000) by money, none at 0 or
  below, plus every key named. Returns the (from_date, limit, keys) of each call."""
  calls: list[tuple[Any, ...]] = []

  async def rpc(_s: Any, _company_id: Any, from_date: Any, limit: int, keys: list[str] | None) -> list[dict[str, Any]]:
    calls.append((from_date, limit, keys))
    ranked = sorted(rows, key=lambda r: -(r["expense_sek"] + r["revenue_sek"]))
    return [r for i, r in enumerate(ranked) if i < max(0, min(limit, 1000)) or r["key"] in (keys or [])]

  monkeypatch.setattr(observed_module, "get_observed_parties_rpc", rpc)
  return calls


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

  async def test_reads_the_ledger_stats_for_the_period_it_is_given_the_whole_history_by_default(
    self, session: AsyncSession, company: Any, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    party = await insert_party(session, company, user.id, display_name="Loopia AB", alias_keys=["loopia"])
    calls = observed_rpc(monkeypatch, [])
    await get_dossier(session, company, str(party), period="12m")
    # No ranked key: the RPC reads only the party's own vouchers.
    assert calls == [(period_start("12m"), 0, ["loopia"])]
    calls.clear()
    await get_dossier(session, company, str(party))
    assert calls == [(None, 0, ["loopia"])]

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


class TestPeriodStart:
  """accounted#18: twelve months before the Swedish calendar day. 23:30 UTC is already the next day in Stockholm."""

  @pytest.mark.parametrize(
    ("instant", "expected"), [(datetime(2026, 7, 1, 23, 30, tzinfo=UTC), "2025-07-02"), (datetime(2026, 1, 15, 23, 30, tzinfo=UTC), "2025-01-16")]
  )
  async def test_the_12_month_period_starts_on_the_swedish_day(self, instant: datetime, expected: str) -> None:
    assert period_start("12m", instant) == expected

  async def test_has_no_start_for_all_time(self) -> None:
    assert period_start("all", datetime(2026, 7, 1, 23, 30, tzinfo=UTC)) is None


class TestGetRegister:
  async def test_leaves_out_a_register_only_person_and_keeps_one_who_is_also_a_customer(self, session: AsyncSession, company: Any, user: User) -> None:
    # Board members and shareholders entered in the Bolaget registers (origin 'bolaget') are not counterparties.
    await insert_party(session, company, user.id, display_name="Anna Ek", kind="person", status="confirmed", origin="bolaget")
    both = await insert_party(session, company, user.id, display_name="Bo Ek", kind="person", status="confirmed", origin="bolaget")
    manual = await insert_party(session, company, user.id, display_name="Cia Ek", kind="person", status="confirmed", origin="manual")
    await insert_customer(session, company, user.id, name="Bo Ek", customer_type="individual", party_id=both)
    register = await get_register(session, company, view="all")
    assert {r["id"] for r in register["rows"]} == {str(both), str(manual)}

  async def test_reads_every_party_past_one_page_each_read_ordered_on_its_unique_id_and_no_invoice_register_at_all(
    self, session: AsyncSession, company: Any, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await session.execute(
      text("""
        INSERT INTO parties (company_id, user_id, display_name, kind, status)
        SELECT :c, :u, 'Kund ' || i || ' AB', 'company', 'confirmed' FROM generate_series(1, 1000) i
      """),
      {"c": company, "u": user.id},
    )
    p0 = await insert_party(session, company, user.id, display_name="Kund 0 AB", kind="company", status="confirmed")
    customer = await insert_customer(session, company, user.id, name="Kund 0 AB", party_id=p0)
    reads: list[str] = []
    real = register_module._rows

    async def rows(s: AsyncSession, sql: str, *args: Any) -> list[dict[str, Any]]:
      reads.append(sql)
      return await real(s, sql, *args)

    monkeypatch.setattr(register_module, "_rows", rows)
    register = await get_register(session, company, view="all")
    assert len(register["rows"]) == 1001
    assert next(r for r in register["rows"] if r["id"] == str(p0))["roles"]["customerId"] == str(customer)
    for table in ("parties", "customers", "suppliers", "party_facts"):
      [read] = [sql for sql in reads if f"FROM {table} " in sql]
      assert "id" in read.split("ORDER BY")[1].replace(",", " ").split()
    assert not [sql for sql in reads if "invoices" in sql]


class TestPastTheObservedRankingCap:
  """accounted#16: get_observed_parties ranks at most 1,000 keys by money, so a party whose keys rank below the cut is
  read by naming them."""

  @staticmethod
  def rows() -> list[dict[str, Any]]:
    def row(key: str, **over: Any) -> dict[str, Any]:
      return {
        "key": key,
        "name": key,
        "variants": [key],
        "variant_count": 1,
        "occurrences": 3,
        "expense_sek": 0,
        "revenue_sek": 0,
        "first_seen": "2025-11-01",
        "last_seen": "2026-09-01",
        "cadence_days": 30,
        "dominant_account_number": "4000",
        "dominant_account_share": 0.8,
        "dominant_account_count": 3,
        "dominant_account_total": 3,
        **over,
      }

    # 1,500 expense-side keys, each bigger than the one after it, then the customer-side key a party owns, last.
    return [row(f"leverantor {i}", expense_sek=1_000_000 - i) for i in range(1500)] + [row("kund ab", revenue_sek=10, dominant_account_number="3011")]

  async def test_the_register_gives_a_party_ranked_below_1000_its_ledger_stats_and_role(
    self, session: AsyncSession, company: Any, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    kund = await insert_party(session, company, user.id, display_name="Kund AB", status="suggested", alias_keys=["kund ab"])
    calls = observed_rpc(monkeypatch, self.rows())
    register = await get_register(session, company, view="suggested", period="all")
    found = next(r for r in register["rows"] if r["id"] == str(kund))
    assert matches(found["stats"], {"revenueSek": 10, "expenseSek": 0, "dominantAccount": "3011"})
    assert found["defaultRoles"] == ["customer"]
    assert calls == [(None, 1000, ["kund ab"])]
    # The observed queue is still the top 1,000 by money, the named key claimed.
    assert register["counts"]["observed"] == 1000
    assert register["observed"] == []

  async def test_the_dossier_reads_its_party_by_key_whatever_the_rank(
    self, session: AsyncSession, company: Any, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    kund = await insert_party(session, company, user.id, display_name="Kund AB", status="suggested", alias_keys=["kund ab"])
    calls = observed_rpc(monkeypatch, self.rows())
    dossier = await get_dossier(session, company, str(kund))
    assert dossier is not None
    assert matches(dossier["party"]["stats"], {"revenueSek": 10, "occurrences": 3})
    assert dossier["party"]["defaultRoles"] == ["customer"]
    assert calls == [(None, 0, ["kund ab"])]


def shop_name(i: int) -> str:
  """A made-up counterpart name per number, each its own alias key: "Butik aaaa", "Butik baaa", …"""
  return "Butik " + "".join(chr(97 + i // 26**k % 26) for k in range(4))


class TestPastOnePageOfBankRows:
  """crm#2146. The TS paged PostgREST 1,000 rows at a time and needed a total order; here each read is one statement, so
  the cases pin the same totals (and the same order) on more rows than a page held."""

  @staticmethod
  async def seed(session: AsyncSession, company: Any, user: User, names: list[str], bank: list[tuple[str, date, int]]) -> None:
    await session.execute(
      text("""
        INSERT INTO counterparty_aliases (company_id, user_id, alias_key, sample_text, display_name, kind, band, source, confidence)
        SELECT :c, :u, k, n, n, 'merchant', 'link', 'model', 1 FROM unnest(CAST(:keys AS text[]), CAST(:names AS text[])) AS a(k, n)
      """),
      {"c": company, "u": user.id, "keys": [alias_key_of({"original_description": n}) for n in names], "names": names},
    )
    await session.execute(
      text("""
        INSERT INTO transactions (company_id, user_id, currency, amount, date, description, original_description, is_ignored, category)
        SELECT :c, :u, 'SEK', a, d, t, t, false, 'uncategorized'
        FROM unnest(CAST(:texts AS text[]), CAST(:dates AS date[]), CAST(:amounts AS numeric[])) AS b(t, d, a)
      """),
      {"c": company, "u": user.id, "texts": [b[0] for b in bank], "dates": [b[1] for b in bank], "amounts": [Decimal(b[2]) for b in bank]},
    )

  async def test_counts_every_bank_row_once_when_rows_that_share_a_date_straddle_a_page_boundary(self, session: AsyncSession, company: Any, user: User) -> None:
    # 2,400 bank rows of 12 counterparts, 30 a day.
    names = [shop_name(i) for i in range(12)]
    bank = [(names[i % 12], date(2026, 1, 1) + timedelta(days=i // 30), -(i + 1)) for i in range(2400)]
    await self.seed(session, company, user, names, bank)
    expected = {n: {"count": 200, "outSek": sum(-b[2] for b in bank if b[0] == n)} for n in names}
    out = await get_counterpart_list(session, company, period="all")
    assert {r["name"]: {"count": r["count"], "outSek": r["outSek"]} for r in out["rows"]} == expected
    assert out["counts"]["unnamedTransactions"] == 0

  async def test_reads_every_counterpart_reading_once_past_1000_of_them(self, session: AsyncSession, company: Any, user: User) -> None:
    names = [shop_name(i) for i in range(1500)]
    await self.seed(session, company, user, names, [(n, date(2022, 1, 1) + timedelta(days=i), -(i + 1)) for i, n in enumerate(names)])
    out = await get_counterpart_list(session, company, period="all")
    assert out["counts"]["read"] == 1500
    assert [r for r in out["rows"] if r["count"] != 1] == []
    assert out["counts"]["unnamedTransactions"] == 0


def party(**over: Any) -> dict[str, Any]:
  return {
    "orgNumber": None,
    "kind": "company",
    "status": "confirmed",
    "roles": {"customerId": None, "supplierId": None},
    "stats": None,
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
