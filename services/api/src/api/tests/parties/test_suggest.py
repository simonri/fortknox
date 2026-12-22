"""Port of src/lib/parties/__tests__/suggest.test.ts (24 cases), the lib test of suggest.ts, ported early by
parties.api.01.

suggestPartiesForCompany's cases stubbed supabase.rpc; here the observed RPC, reports' get_ledger_key_evidence stub
and apply_party_suggestions are replaced the same way, and the existing-party reads run on the company's real rows.
"""

from datetime import UTC, date, datetime
from typing import Any

import pytest
from api.models.user import User
from api.parties import observed as observed_module
from api.parties import rpc
from api.parties import suggest as suggest_module
from api.parties.ledger_key import core_key, display_name_from_voucher_text
from api.parties.register import similar_among
from api.parties.rpc import RpcError
from api.parties.suggest import build_suggestions, plan_duplicate_merges, suggest_parties_for_company
from api.reports import service as reports_service
from api.tests.parties.conftest import insert_party
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORG = "5564300142"


def observed(**over: Any) -> dict[str, Any]:
  return {
    "name": over["key"].upper(),
    "variants": [],
    "variant_count": 1,
    "occurrences": 3,
    "expense_sek": 3000,
    "revenue_sek": 0,
    "first_seen": "2026-01-10",
    "last_seen": "2026-03-10",
    "cadence_days": 30,
    "dominant_account_number": "4000",
    "dominant_account_share": 0.6,
    "dominant_account_count": 2,
    "dominant_account_total": 3,
    "label": "party",
    "rhythm": "monthly",
    **over,
  }


def evidence(**over: Any) -> dict[str, Any]:
  return {"docs": 0, "self_docs": 0, "orgs": [], "vat_numbers": [], "names": [], "bankgiro": [], "plusgiro": [], **over}


def existing(id_: str, display_name: str, org_number: str | None = None, alias_keys: list[str] | None = None, status: str = "confirmed") -> dict[str, Any]:
  return {"id": id_, "display_name": display_name, "org_number": org_number, "alias_keys": alias_keys or [], "status": status}


class TestCoreKey:
  async def test_strips_ap_prefixes_digit_runs_and_legal_forms(self) -> None:
    assert core_key("levfakt beijer byggmaterial ab 2089") == "beijer byggmaterial"
    assert core_key("Fortnox Finans AB") == "fortnox finans"
    assert core_key("inköp av varor") == "av varor"


class TestDisplayNameFromVoucherText:
  async def test_drops_ap_ar_prefixes_and_supplier_numbers_but_keeps_casing_and_legal_form(self) -> None:
    assert display_name_from_voucher_text("Levfakt BEIJER BYGGMATERIAL AB (2089)") == "BEIJER BYGGMATERIAL AB"
    assert display_name_from_voucher_text("Levfakt Beijer Byggmaterial AB, 097") == "Beijer Byggmaterial AB"
    assert display_name_from_voucher_text("Kundbet Acme Konsult AB") == "Acme Konsult AB"
    assert display_name_from_voucher_text("Leverantörsfaktura från 18 Loopia") == "Loopia"
    assert display_name_from_voucher_text("UBER *TRIP HELP.UBER.COM") == "UBER *TRIP HELP.UBER.COM"
    assert display_name_from_voucher_text("Inköp av varor") == "Inköp av varor"


class TestBuildSuggestions:
  async def test_skips_keys_the_pre_classifier_does_not_call_party(self) -> None:
    r = build_suggestions(observed=[observed(key="inköp av varor", label="category"), observed(key="lön mars", label="payroll")], evidence=[], existing=[])
    assert r["items"] == []
    assert r["skipped"] == [{"key": "inköp av varor", "label": "category"}, {"key": "lön mars", "label": "payroll"}]

  async def test_creates_a_new_suggested_party_from_the_ledger_alone_with_ledger_facts_and_a_reason(self) -> None:
    [item] = build_suggestions(observed=[observed(key="beijer byggmaterial")], evidence=[], existing=[])["items"]
    assert "party_id" not in item and "org_number" not in item
    assert item["origin"] == "ledger"
    assert item["display_name"] == "BEIJER BYGGMATERIAL"
    assert item["alias_keys"] == ["beijer byggmaterial"]
    assert (item["reason"]["attach"], item["reason"]["occurrences"]) == ("new", 3)
    assert [f["field"] for f in item["facts"]] == ["dominant_account", "cadence_days", "voucher_text"]
    assert item["identities"] == []

  async def test_uses_the_document_hard_key_org_number_printed_name_vat_and_identities(self) -> None:
    ev = evidence(
      key="beijer byggmaterial",
      docs=3,
      orgs=[{"org": ORG, "n": 3}],
      vat_numbers=[{"vat": f"SE{ORG}01", "n": 3}],
      names=[{"name": "Beijer Byggmaterial AB", "n": 3}],
      bankgiro=[{"value": "53170900", "n": 3, "first_seen": "2026-01-10", "last_seen": "2026-03-10"}],
    )
    [item] = build_suggestions(observed=[observed(key="beijer byggmaterial")], evidence=[ev], existing=[])["items"]
    assert (item["org_number"], item["origin"], item["display_name"], item["legal_name"]) == (
      ORG,
      "document",
      "Beijer Byggmaterial AB",
      "Beijer Byggmaterial AB",
    )
    assert item["vat_number"] == f"SE{ORG}01"
    assert item["identities"] == [{"scheme": "bankgiro", "value": "53170900", "first_seen": "2026-01-10", "last_seen": "2026-03-10", "seen_count": 3}]
    assert [f["field"] for f in item["facts"]] == ["dominant_account", "cadence_days", "org_number", "legal_name", "voucher_text"]
    assert item["reason"]["org_number"] == ORG

  async def test_names_the_legal_person_in_an_assistant_written_text_and_takes_a_foreign_vat_number_only_on_the_expense_side(self) -> None:
    text = "Utlägg Framer · Framer B.V. (NL), webbdesignverktyg. Säljaren debiterat svensk moms via OSS (NL VAT NL853695386B01 på fakturan)."
    [expense] = build_suggestions(observed=[observed(key="utlägg framer", name=text, expense_sek=500, revenue_sek=0)], evidence=[], existing=[])["items"]
    assert expense["display_name"] == "Framer B.V."
    assert expense["vat_number"] == "NL853695386B01"
    country = next(f for f in expense["facts"] if f["field"] == "country")
    assert (country["value"], country["source"]) == ("NL", "ledger")
    texts = next(f for f in expense["facts"] if f["field"] == "voucher_text")
    assert (texts["value"], texts["source"]) == ([text], "ledger")
    [revenue] = build_suggestions(observed=[observed(key="framer intäkt", name=text, expense_sek=0, revenue_sek=500)], evidence=[], existing=[])["items"]
    assert "vat_number" not in revenue
    assert not any(f["field"] == "vat_number" for f in revenue["facts"])

  async def test_groups_keys_that_name_the_same_legal_person_into_one_suggestion_and_attaches_to_an_existing_party_by_exact_legal_name(self) -> None:
    tic1 = "TIC identity     BG 0000005786439 Bg-bet. via internet · Faktura 20250746, The Intelligence Company AB (publ). TIC Identity-abonnemang."
    tic2 = "Utbetalning leverantörsfaktura 20250928, The Intelligence Company AB (publ)"
    r = build_suggestions(
      observed=[
        observed(key="tic identity", name=tic1, expense_sek=2385, occurrences=1, first_seen="2026-02-01", last_seen="2026-02-01"),
        observed(
          key="utbetalning leverantörsfaktura the intelligence company publ",
          name=tic2,
          expense_sek=2385,
          occurrences=1,
          first_seen="2026-03-01",
          last_seen="2026-03-01",
        ),
      ],
      evidence=[],
      existing=[],
    )
    [item] = r["items"]
    assert item["display_name"] == "The Intelligence Company AB (publ)"
    assert item["name_anchored"] is True
    assert item["alias_keys"] == ["tic identity", "utbetalning leverantörsfaktura the intelligence company publ"]
    reason = item["reason"]
    assert (reason["occurrences"], reason["expense_sek"], reason["first_seen"], reason["last_seen"]) == (2, 4770, "2026-02-01", "2026-03-01")

    confirmed = existing("p-tic", "The Intelligence Company AB (publ)", org_number="5594871682")
    [attached] = build_suggestions(observed=[observed(key="tic identity", name=tic1)], evidence=[], existing=[confirmed])["items"]
    assert (attached["party_id"], attached["reason"]["attach"]) == ("p-tic", "legal_name")

    # A different org number on the key side is a different company with a confusable name.
    [other] = build_suggestions(
      observed=[observed(key="tic identity", name=tic1)],
      evidence=[evidence(key="tic identity", docs=1, orgs=[{"org": "5560125790", "n": 1}])],
      existing=[confirmed],
    )["items"]
    assert "party_id" not in other
    # A bank memo head never groups or attaches by name.
    [memo] = build_suggestions(
      observed=[observed(key="beijer byggmaterial", name="BEIJER BYGGMATERIAL 2089")], evidence=[], existing=[existing("p-b", "BEIJER BYGGMATERIAL")]
    )["items"]
    assert "party_id" not in memo and "name_anchored" not in memo

  async def test_attaches_a_new_key_to_the_party_confirmed_under_the_pre_2026_09_04_key_for_the_same_vouchers(self) -> None:
    text = "Webhallen Oktober · Dataskärmar till kontoret"
    confirmed = existing("p-web", text, alias_keys=["webhallen oktober dataskärmar till kontoret"])
    [item] = build_suggestions(observed=[observed(key="webhallen", name=text)], evidence=[], existing=[confirmed])["items"]
    assert (item["party_id"], item["reason"]["attach"], item["alias_keys"]) == ("p-web", "alias_key", ["webhallen"])

  async def test_withholds_the_hard_key_and_identities_when_a_key_mixes_two_org_numbers(self) -> None:
    ev = evidence(
      key="vattenfall",
      docs=4,
      orgs=[{"org": ORG, "n": 2}, {"org": "5560125790", "n": 2}],
      bankgiro=[{"value": "51108348", "n": 4, "first_seen": "2026-01-01", "last_seen": "2026-04-01"}],
    )
    [item] = build_suggestions(observed=[observed(key="vattenfall")], evidence=[ev], existing=[])["items"]
    assert "org_number" not in item
    assert item["identities"] == []
    assert item["reason"]["ambiguous_orgs"] == [ORG, "5560125790"]

  async def test_attaches_to_an_existing_party_by_org_number_then_by_exact_alias_key_never_by_name(self) -> None:
    r = build_suggestions(
      observed=[observed(key="beijer byggmaterial"), observed(key="loopia"), observed(key="fortnox finans")],
      evidence=[evidence(key="beijer byggmaterial", docs=1, orgs=[{"org": ORG, "n": 1}])],
      existing=[
        existing("p-org", "Beijer AB", org_number=ORG),
        existing("p-alias", "Loopia", alias_keys=["loopia"], status="suggested"),
        existing("p-fortnox", "Fortnox AB", org_number="5566661012"),
      ],
    )
    beijer, loopia, fortnox = r["items"]
    assert (beijer["party_id"], beijer["reason"]["attach"]) == ("p-org", "org_number")
    assert (loopia["party_id"], loopia["reason"]["attach"]) == ("p-alias", "alias_key")
    # Same trade name is a question for a person, not a merge.
    assert "party_id" not in fortnox
    assert fortnox["reason"]["attach"] == "new"
    assert "similar_to" not in fortnox["reason"]

  async def test_sends_a_key_to_the_archived_party_that_still_holds_its_org_number_not_to_the_alias_party_that_lacks_it(self) -> None:
    # The unique index counts an archived party until it is merged away: writing its org number onto the alias party is
    # a duplicate key.
    [item] = build_suggestions(
      observed=[observed(key="beijer byggmaterial")],
      evidence=[evidence(key="beijer byggmaterial", docs=1, orgs=[{"org": ORG, "n": 1}])],
      existing=[existing("p-alias", "Beijer", alias_keys=["beijer byggmaterial"], status="suggested")],
      archived_org_holders=[{"id": "p-archived", "org_number": ORG}],
    )["items"]
    assert item["party_id"] == "p-archived"
    assert item["reason"]["attach"] == "org_number"

  @staticmethod
  def two_keys_one_org() -> list[dict[str, Any]]:
    return [evidence(key=k, docs=1, orgs=[{"org": ORG, "n": 1}]) for k in ("beijer byggmaterial", "bb bygg")]

  async def test_keeps_one_org_number_on_one_party_when_two_keys_of_the_same_run_bring_it_whichever_comes_first(self) -> None:
    for keys in (["bb bygg", "beijer byggmaterial"], ["beijer byggmaterial", "bb bygg"]):
      items = build_suggestions(
        observed=[observed(key=k) for k in keys],
        evidence=self.two_keys_one_org(),
        existing=[existing("p-alias", "Beijer", alias_keys=["beijer byggmaterial"], status="suggested")],
      )["items"]
      # The new key would otherwise create a party with the number, and the alias party could then never take it.
      assert [i.get("party_id") for i in items] == ["p-alias", "p-alias"]
      assert next(i for i in items if i["key"] == "bb bygg")["reason"]["attach"] == "org_number"
      assert next(i for i in items if i["key"] == "beijer byggmaterial")["reason"]["attach"] == "alias_key"

  async def test_gives_an_org_number_two_alias_parties_both_lack_to_the_first_and_sends_the_second_key_there(self) -> None:
    items = build_suggestions(
      observed=[observed(key="beijer byggmaterial"), observed(key="bb bygg")],
      evidence=self.two_keys_one_org(),
      existing=[
        existing("p-1", "Beijer", alias_keys=["beijer byggmaterial"]),
        existing("p-2", "BB Bygg", alias_keys=["bb bygg"], status="suggested"),
      ],
    )["items"]
    assert [i.get("party_id") for i in items] == ["p-1", "p-1"]

  async def test_leaves_a_key_on_its_alias_party_when_that_party_has_another_org_number_of_its_own(self) -> None:
    items = build_suggestions(
      observed=[observed(key="beijer byggmaterial"), observed(key="bb bygg")],
      evidence=self.two_keys_one_org(),
      existing=[existing("p-other", "Beijer", "5566661012", ["beijer byggmaterial"])],
    )["items"]
    # The RPC never overwrites an org number, so nothing collides here.
    assert [i.get("party_id") for i in items] == ["p-other", None]

  async def test_reports_same_core_live_parties_as_similar_to_on_new_suggestions(self) -> None:
    [item] = build_suggestions(
      observed=[observed(key="beijer byggmaterial")], evidence=[], existing=[existing("p1", "Levfakt Beijer Byggmaterial AB 2089", status="suggested")]
    )["items"]
    assert "party_id" not in item
    assert item["reason"]["similar_to"] == [{"party_id": "p1", "display_name": "Levfakt Beijer Byggmaterial AB 2089"}]


def raw_observed(
  key: str, name: str, occurrences: int, expense: int, first: str, last: str, cadence: int | None, account: str, share: float, count: int, total: int
) -> dict[str, Any]:
  return {
    "key": key,
    "name": name,
    "variants": [],
    "variant_count": 1,
    "occurrences": occurrences,
    "expense_sek": expense,
    "revenue_sek": 0,
    "first_seen": first,
    "last_seen": last,
    "cadence_days": cadence,
    "dominant_account_number": account,
    "dominant_account_share": share,
    "dominant_account_count": count,
    "dominant_account_total": total,
  }


class TestSuggestPartiesForCompany:
  @pytest.fixture
  def stub(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"observed": [], "evidence": [], "apply": None, "calls": []}

    async def observed_rpc(*_args: Any) -> Any:
      state["calls"].append("get_observed_parties")
      return state["observed"]

    async def evidence_rpc(_s: Any, _c: Any) -> Any:
      state["calls"].append("get_ledger_key_evidence")
      return state["evidence"]

    async def apply(_s: Any, company_id: Any, user_id: Any, items: Any) -> Any:
      state["calls"].append(("apply_party_suggestions", company_id, user_id, [i["key"] for i in items]))
      return state["apply"]

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", observed_rpc)
    monkeypatch.setattr(reports_service, "get_ledger_key_evidence", evidence_rpc)
    monkeypatch.setattr(rpc, "apply_party_suggestions", apply)
    return state

  async def test_runs_observed_evidence_existing_apply_and_sums_the_rpc_summary(self, session: AsyncSession, company: Any, stub: dict[str, Any]) -> None:
    stub["observed"] = [
      raw_observed("beijer byggmaterial", "BEIJER", 3, 3000, "2026-01-10", "2026-03-10", 30, "4000", 0.6, 2, 3),
      raw_observed("inköp av varor", "Inköp av varor", 1, 300, "2026-03-15", "2026-03-15", None, "4010", 0.5, 1, 1),
    ]
    stub["apply"] = {"created": 1, "attached": 0, "identities": 0, "facts": 2}
    summary = await suggest_parties_for_company(session, company, "user")
    assert summary == {"observed": 2, "suggested": 1, "skipped": 1, "created": 1, "attached": 0, "identities": 0, "facts": 2, "merged": 0}
    assert ("apply_party_suggestions", company, "user", ["beijer byggmaterial"]) in stub["calls"]

  async def test_does_not_call_apply_when_nothing_is_a_party(self, session: AsyncSession, company: Any, stub: dict[str, Any]) -> None:
    summary = await suggest_parties_for_company(session, company, "user")
    assert summary["suggested"] == 0
    assert not any(isinstance(c, tuple) and c[0] == "apply_party_suggestions" for c in stub["calls"])

  async def test_surfaces_rpc_errors(self, session: AsyncSession, company: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(*_args: Any) -> Any:
      raise RpcError("boom")

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", failing)
    with pytest.raises(RuntimeError, match="get_observed_parties failed: boom"):
      await suggest_parties_for_company(session, company, "user")

  async def test_reads_the_parties_in_a_total_order_created_at_then_id(
    self, session: AsyncSession, company: Any, user: User, stub: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Every party one run creates shares a created_at.
    ids = [str(await insert_party(session, company, user.id, display_name=f"Part {i} AB")) for i in range(8)]
    seen: list[list[str]] = []
    monkeypatch.setattr(suggest_module, "plan_duplicate_merges", lambda parties: seen.append([str(p["id"]) for p in parties]) or [])
    await suggest_parties_for_company(session, company, "user")
    assert seen == [sorted(ids)]

  async def test_hands_the_archived_holders_of_an_org_number_to_the_builder(
    self, session: AsyncSession, company: Any, user: User, stub: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Fortknox: the oracle covers the archived holder in build_suggestions only; this holds the read that feeds it.
    archived = await insert_party(session, company, user.id, display_name="Beijer AB", org_number=ORG, archived_at=datetime(2026, 1, 1, tzinfo=UTC))
    stub["observed"] = [raw_observed("beijer byggmaterial", "BEIJER", 3, 3000, "2026-01-10", "2026-03-10", 30, "4000", 0.6, 2, 3)]
    stub["evidence"] = [evidence(key="beijer byggmaterial", docs=1, orgs=[{"org": ORG, "n": 1}])]
    sent: list[dict[str, Any]] = []

    async def apply(_s: Any, _company_id: Any, _user_id: Any, items: Any) -> Any:
      sent.extend(items)
      return {}

    monkeypatch.setattr(rpc, "apply_party_suggestions", apply)
    await suggest_parties_for_company(session, company, "user")
    assert [str(i["party_id"]) for i in sent] == [str(archived)]

  async def test_does_not_ask_to_merge_a_party_into_itself_when_a_read_lists_it_twice(self) -> None:
    twice = [dup("p-1", "Kontoret AB", None, "suggested", date(2026, 10, 1))] * 2
    assert plan_duplicate_merges(twice) == []

  async def test_treats_nothing_to_merge_as_done_and_still_fails_on_any_other_merge_error(
    self, session: AsyncSession, company: Any, user: User, stub: dict[str, Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    for _ in range(2):
      await insert_party(session, company, user.id, display_name="Kontoret AB", status="suggested")
    message = "merge_parties: nothing to merge"

    async def merge(*_args: Any) -> Any:
      raise RpcError(message)

    monkeypatch.setattr(rpc, "merge_parties", merge)
    assert (await suggest_parties_for_company(session, company, "user"))["merged"] == 0
    message = "merge_parties: survivor is not a live party of this company"
    with pytest.raises(RuntimeError, match="merge_parties failed"):
      await suggest_parties_for_company(session, company, "user")


class TestSimilarAmong:
  async def test_pairs_same_core_and_whole_word_extended_names_never_unrelated_ones(self) -> None:
    m = similar_among(
      [
        {"id": "a", "display_name": "Fortnox AB", "alias_keys": ["fortnox"]},
        {"id": "b", "display_name": "Fortnox Finans AB", "alias_keys": ["fortnox finans"]},
        {"id": "c", "display_name": "Rikshem Uppsala KB", "alias_keys": []},
        {"id": "d", "display_name": "Rikshem", "alias_keys": []},
        {"id": "e", "display_name": "Fortum Markets AB", "alias_keys": []},
        {"id": "f", "display_name": "Levfakt Beijer Byggmaterial AB 2089", "alias_keys": ["beijer byggmaterial"]},
        {"id": "g", "display_name": "BEIJER BYGGMATERIAL", "alias_keys": []},
      ]
    )
    assert [s["id"] for s in m["a"]] == ["b"]
    assert [s["id"] for s in m["b"]] == ["a"]
    assert [s["id"] for s in m["c"]] == ["d"]
    assert m["e"] == []
    assert [s["id"] for s in m["f"]] == ["g"]


def dup(id_: str, name: str, org: str | None, status: str, created: date) -> dict[str, Any]:
  return {"id": id_, "display_name": name, "org_number": org, "status": status, "created_at": created}


class TestPlanDuplicateMerges:
  async def test_folds_namesakes_into_the_one_with_an_org_number_then_a_confirmed_one_then_the_oldest(self) -> None:
    plans = plan_duplicate_merges(
      [
        dup("a", "The Intelligence Company AB (publ)", None, "suggested", date(2026, 6, 1)),
        dup("b", "The Intelligence Company AB (publ) ", None, "suggested", date(2026, 7, 1)),
        dup("c", "the intelligence company ab (publ)", "5594871682", "confirmed", date(2026, 8, 1)),
        dup("d", "Anthropic PBC", None, "suggested", date(2026, 5, 1)),
        dup("e", "Anthropic PBC", None, "suggested", date(2026, 6, 1)),
        dup("f", "Anthropic, PBC", None, "suggested", date(2026, 6, 2)),
      ]
    )
    # The comma is punctuation, not a different company.
    assert plans == [{"survivorId": "c", "mergedIds": ["a", "b"]}, {"survivorId": "d", "mergedIds": ["e", "f"]}]

  async def test_leaves_namesakes_with_two_different_org_numbers_alone(self) -> None:
    assert (
      plan_duplicate_merges(
        [dup("a", "Kontoret AB", "5560000001", "confirmed", date(2026, 1, 1)), dup("b", "Kontoret AB", "5560000002", "confirmed", date(2026, 2, 1))]
      )
      == []
    )
