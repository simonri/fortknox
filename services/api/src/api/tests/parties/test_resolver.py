"""Ports of the counterpart resolver lib tests, ported early by parties.api.01:

- src/lib/parties/resolver/__tests__/preclean.test.ts (19 cases)
- src/lib/parties/resolver/__tests__/plan.test.ts (13 cases)
- src/lib/parties/resolver/__tests__/model-reading.test.ts (9 cases)
- src/lib/parties/resolver/__tests__/directory.test.ts (12 cases)
- src/lib/parties/resolver/__tests__/run.test.ts (7 cases)
- src/lib/parties/resolver/__tests__/run-model-failure.test.ts (1 case)

The directory and run cases queued Supabase answers; here the rows are real: the promoted directory rows, the
company's transactions, aliases and parties are inserted and the ported reads run against them.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.ai.types import AiUsage
from api.models.user import User
from api.parties.directory import PromotionCandidate, directory_keys_for, lookup_directory, match_seed, match_seed_text, promote_if_shared
from api.parties.ledger_key import ledger_key
from api.parties.resolver import run as run_module
from api.parties.resolver.model_reading import (
  ModelReading,
  ReaderCandidate,
  ReaderLine,
  VerifyLine,
  is_grounded,
  parse_reading,
  read_counterparts,
  verify_counterparts,
)
from api.parties.resolver.plan import DirectoryHit, DocumentHit, IdentityHit, LedgerHit, PlanInput, RegisterMatch, band_for, plan_alias
from api.parties.resolver.preclean import Giro, extract_domain, parse_lb_line, preclean, repair_charset, split_rail, strip_noise
from api.parties.resolver.run import candidates_for, group_strings, resolve_company_counterparts, resolver_mode
from api.settings import settings
from api.tests.fixtures.pg import insert_company, insert_transaction, insert_user
from api.tests.parties.conftest import insert_party
from api.workspace import service as workspace_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


# ── preclean ────────────────────────────────────────────────────────────


class TestRepairCharset:
  async def test_maps_iso_646_se_braces_to_swedish_letters_when_the_text_has_none(self) -> None:
    assert repair_charset("OC H{rn|sand AB") == "OC Härnösand AB"
    assert repair_charset("H¦gan{s") == "Höganäs"

  async def test_leaves_text_that_already_carries_swedish_letters_alone(self) -> None:
    assert repair_charset("Åhléns {city}") == "Åhléns {city}"


class TestParseLbLine:
  async def test_reads_the_payee_not_the_payer_block_out_of_a_bankgiro_payment_file_line(self) -> None:
    assert parse_lb_line("2617264 DBT.LEVERANTOREN AB 144 240 2617264 350 Exempel Exempel AB c/o Kim Exempel") == ("LEVERANTOREN AB", None)

  async def test_keeps_the_giro_number_when_the_payee_is_written_with_one(self) -> None:
    assert parse_lb_line("1655882244684 DBT.5050-1055 SKATTEVERK 144 240 1655882244684 350 Exempelbolaget AB") == ("SKATTEVERK", Giro("bg", "5050-1055"))

  async def test_stops_at_the_fnr_field(self) -> None:
    lb = parse_lb_line("240 DBT.126-5974 ANNA EXEMPEL Fnr 1180 144 Fnr 1180 350 Exempelbolaget AB")
    assert lb is not None and lb[0] == "ANNA EXEMPEL"

  async def test_is_null_for_ordinary_memos(self) -> None:
    assert parse_lb_line("Kortköp 260828 KRONANS APOTEK AB") is None


class TestSplitRail:
  async def test_splits_facilitator_submerchant_into_rail_and_merchant(self) -> None:
    assert split_rail("PAYPAL *LINKEDIN,35314369001,GB Kortköp")[:2] == ("PayPal", "LINKEDIN,35314369001,GB Kortköp")
    assert split_rail("K*SODASTREAM")[:2] == ("Klarna", "SODASTREAM")
    assert split_rail("PADDLE.NET* PUBLER.COM K1687 Kortköp/uttag")[0] == "Paddle"
    assert split_rail("SP PRINTIT K7739 Kortköp/uttag")[:2] == ("Shopify Payments", "PRINTIT K7739 Kortköp/uttag")

  async def test_treats_a_bare_reference_after_the_star_as_no_sub_merchant(self) -> None:
    assert split_rail("SHOPIFY* 54983") == (None, None, None)
    assert split_rail("ZETTLE_*12345")[:2] == ("Zettle", None)

  async def test_reads_the_payer_out_of_a_stripe_payment_and_keeps_the_fee_on_stripe(self) -> None:
    assert split_rail("Stripe-betalning Erik Exempel")[:2] == ("Stripe", "Erik Exempel")
    assert split_rail("Stripe-avgift (Stripe-betalning Erik Exempel)")[2] == "Stripe"
    assert split_rail("Stripe: Automatic Taxes (2026-08-20): Automatic tax")[2] == "Stripe"

  async def test_names_the_facilitator_itself_when_the_star_part_is_a_reference(self) -> None:
    assert split_rail("FACEBK *EG3BLLVQF2")[2] == "Meta"
    assert split_rail("BKG*BOOKING.COM HOTEL K3667 Kortköp/uttag")[2] == "Booking.com"
    assert split_rail("APPLE.COM/BILL 866-712-7753 Kortköp")[2] == "Apple"


class TestStripNoise:
  async def test_removes_card_suffixes_method_words_and_dates(self) -> None:
    assert strip_noise("Hotel at Booking.com K3667 Kortköp/uttag")[0] == "Hotel at Booking.com"
    assert strip_noise("Kortköp 260822 WILLYS VARMDO KOPCEN")[0] == "WILLYS VARMDO KOPCEN"
    assert strip_noise("UBER    TRIP/26-04-16")[0] == "UBER TRIP"
    assert strip_noise("LinkedIn Pre P30426919 K9263: Kortköp/uttag")[0] == "LinkedIn Pre"

  async def test_reads_the_country_out_of_a_city_cc_memo_tail(self) -> None:
    assert strip_noise("ANTHROPIC* CLAUDE SUB,SAN FRANCISCO,US Kortköp") == ("ANTHROPIC* CLAUDE SUB", "US")
    assert strip_noise("SNABBGROSS VARBERG,VARBERG,SE Kortköp") == ("SNABBGROSS VARBERG", "SE")

  async def test_unwraps_wise_card_lines_to_the_merchant(self) -> None:
    assert strip_noise("CARD-3500367590 Card transaction of 251.00 SEK issued by Elgiganten.se Kistad")[0] == "Elgiganten.se Kistad"


class TestExtractDomain:
  async def test_finds_a_host_in_the_memo(self) -> None:
    assert extract_domain("UBER *TRIP HELP.UBER.COM") == "help.uber.com"
    assert extract_domain("Kortköp 260202 NETFLIX.COM") == "netflix.com"
    assert extract_domain("Hetzner Online www.hetzner.c Kortköp/uttag") is None


class TestPreclean:
  async def test_produces_the_template_key_as_alias_key_and_the_classifier_label(self) -> None:
    p = preclean("Lön Anna Juni Överföring via internet")
    assert p.label == "payroll"
    assert len(p.alias_key) > 0

  async def test_anchors_on_a_legal_form_name_in_the_text(self) -> None:
    p = preclean("Kortköp 260828 KRONANS APOTEK AB")
    assert p.legal_name is not None and p.legal_name.name.lower() == "kronans apotek ab"
    assert p.text == "KRONANS APOTEK AB"

  async def test_uses_the_payment_file_payee_as_the_text_and_keeps_the_giro(self) -> None:
    p = preclean("1655882244684 DBT.5050-1055 SKATTEVERK 144 240 1655882244684 350 Exempelbolaget AB Kim Exempel")
    assert (p.lb_payee, p.text, p.giro, p.legal_name) == ("SKATTEVERK", "SKATTEVERK", Giro("bg", "5050-1055"), None)

  async def test_splits_the_rail_off_and_keeps_the_sub_merchant_as_the_text(self) -> None:
    p = preclean("PAYPAL *ATLASSIANUS,4029357733,US Kortköp")
    assert (p.rail, p.text, p.country) == ("PayPal", "ATLASSIANUS", "US")

  async def test_does_not_read_a_card_suffix_as_a_rail(self) -> None:
    p = preclean("LinkedIn Pre P30426919 K9263: Kortköp/uttag")
    assert (p.rail, p.text) == (None, "LinkedIn Pre")


# ── plan ────────────────────────────────────────────────────────────────


def reading(**over: Any) -> ModelReading:
  base: dict[str, Any] = {
    "i": 1,
    "pick": None,
    "counterpart": "Squarespace",
    "kind": "merchant",
    "rail": None,
    "country": None,
    "what": "Webbplatsbyggare",
    "confidence": "high",
    "grounded": True,
    "model": "haiku",
  }
  return ModelReading(**{**base, **over})


def has(decision: Any, **expected: Any) -> bool:
  got = decision.to_dict() if hasattr(decision, "to_dict") else decision
  return all(got.get(k) == v for k, v in expected.items())


class TestBandFor:
  async def test_maps_confidence_to_the_three_bands(self) -> None:
    assert [band_for(c) for c in (0.95, 0.8, 0.79, 0.6, 0.59)] == ["link", "link", "tentative", "tentative", "nil"]


class TestPlanAlias:
  async def test_names_nothing_for_salary_and_category_text_whatever_the_model_says(self) -> None:
    d = plan_alias(PlanInput(pre=preclean("Lön Anna Juni Överföring via internet"), model=reading(counterpart="Jakob", kind="person")))
    assert (d.band, d.kind, d.display_name) == ("nil", "payroll", None)

  async def test_links_a_text_the_company_booked_before_to_its_own_party_after_a_document_and_before_the_directory(self) -> None:
    pre = preclean("Webhallen Oktober")
    ledger = LedgerHit(party_id="p-web", name="Webhallen Sverige AB", confirmed=True)
    d = plan_alias(PlanInput(pre=pre, ledger=ledger, directory=DirectoryHit(name="Webhallen", kind="merchant", confidence=0.95)))
    assert has(d, partyId="p-web", displayName="Webhallen Sverige AB", source="ledger", band="link", confidence=0.96)
    doc = plan_alias(PlanInput(pre=pre, ledger=ledger, document=DocumentHit(supplier_name="Webhallen Sverige AB", party_id="p-web")))
    assert doc.source == "document"
    suggested = plan_alias(PlanInput(pre=pre, ledger=LedgerHit(party_id="p-web", name="Webhallen Sverige AB", confirmed=False)))
    assert has(suggested, partyId="p-web", source="ledger", confidence=0.9, band="link")

  async def test_keeps_a_salary_line_off_a_suggested_party_but_not_off_a_confirmed_one(self) -> None:
    pre = preclean("Lön Anna Juni Överföring via internet")
    assert has(plan_alias(PlanInput(pre=pre, ledger=LedgerHit("p-j", "Lön Jakob", False))), band="nil", partyId=None)
    assert has(plan_alias(PlanInput(pre=pre, ledger=LedgerHit("p-j", "Anna Exempel", True))), partyId="p-j", source="ledger")

  async def test_lets_a_document_outrank_the_directory_and_the_model(self) -> None:
    d = plan_alias(
      PlanInput(
        pre=preclean("Hotel at Booking.com K3667 Kortköp/uttag"),
        document=DocumentHit(supplier_name="Strandhotellet AB", party_id="p-1"),
        directory=DirectoryHit(name="Booking.com", kind="merchant", confidence=0.95),
        model=reading(counterpart="Booking.com"),
      )
    )
    assert has(d, source="document", displayName="Strandhotellet AB", partyId="p-1", band="link", kind="invoice_supplier")

  async def test_takes_the_directory_before_the_model_and_marks_a_giro_hit_as_an_anchor(self) -> None:
    via_directory = plan_alias(
      PlanInput(
        pre=preclean("SQSP  WORKSP"),
        directory=DirectoryHit(name="Squarespace", kind="merchant", confidence=0.95, what="Webbplatsbyggare, SaaS"),
        model=reading(counterpart="Something Else"),
      )
    )
    assert has(via_directory, source="directory", displayName="Squarespace", band="link", what="Webbplatsbyggare, SaaS")
    via_giro = plan_alias(
      PlanInput(
        pre=preclean("1655882244684 DBT.5050-1055 SKATTEVERK 144 240 1655882244684 350 Exempelbolaget AB"),
        directory=DirectoryHit(name="Skatteverket", kind="authority", confidence=0.98, via_giro=True),
      )
    )
    assert has(via_giro, source="anchor", displayName="Skatteverket", kind="authority", confidence=0.98)

  async def test_lets_a_brand_in_the_directory_beat_the_category_label_and_a_giro_beat_the_payroll_label(self) -> None:
    sj = plan_alias(PlanInput(pre=preclean("SJ biljetter Överföring via internet"), directory=DirectoryHit(name="SJ", kind="merchant", confidence=0.95)))
    assert has(sj, displayName="SJ", band="link", source="directory")
    skatt = plan_alias(
      PlanInput(
        pre=preclean("Skatt lön Juni BG 0000050501055 Bg-bet. via internet"),
        directory=DirectoryHit(name="Skatteverket", kind="authority", confidence=0.98, via_giro=True),
      )
    )
    assert has(skatt, displayName="Skatteverket", source="anchor", band="link")
    assert has(plan_alias(PlanInput(pre=preclean("Lön Anna Juni Överföring via internet"))), kind="payroll", band="nil")

  async def test_takes_a_giro_number_the_register_already_knows_before_anything_else(self) -> None:
    d = plan_alias(
      PlanInput(
        pre=preclean("TIC identity BG 0000005786439 Bg-bet. via internet"),
        identity=IdentityHit(party_id="p-tic", name="The Intelligence Company AB (publ)"),
        directory=DirectoryHit(name="Other", kind="merchant", confidence=0.95),
      )
    )
    assert has(d, partyId="p-tic", displayName="The Intelligence Company AB (publ)", confidence=0.98, source="anchor")

  async def test_anchors_on_a_legal_form_name_without_a_model(self) -> None:
    d = plan_alias(PlanInput(pre=preclean("Kortköp 260828 KRONANS APOTEK AB")))
    assert d.source == "anchor"
    assert d.display_name is not None and "kronans apotek ab" in d.display_name.lower()
    assert d.band == "link"

  async def test_grades_a_model_reading_by_its_confidence_and_the_verify_verdict(self) -> None:
    pre = preclean("SQSP  WORKSP")
    assert has(plan_alias(PlanInput(pre=pre, model=reading(confidence="high"))), source="model", band="link", confidence=0.85, needsVerify=False)
    assert has(plan_alias(PlanInput(pre=pre, model=reading(confidence="medium"))), band="tentative", confidence=0.65, needsVerify=True)
    assert has(plan_alias(PlanInput(pre=pre, model=reading(confidence="medium"), verify="yes")), band="link", confidence=0.8, verified=True)
    assert has(plan_alias(PlanInput(pre=pre, model=reading(confidence="medium"), verify="no")), band="nil", verified=True)
    assert has(plan_alias(PlanInput(pre=pre, model=reading(confidence="low"))), band="nil", displayName="Squarespace")

  async def test_resolves_a_pick_to_the_register_party_and_lifts_it_to_the_link_band(self) -> None:
    d = plan_alias(
      PlanInput(
        pre=preclean("Anthropic, PBC"),
        model=reading(pick="p1", counterpart="Anthropic", confidence="medium"),
        candidates_by_id={"p1": RegisterMatch(party_id="party-anthropic", name="Anthropic")},
      )
    )
    assert has(d, partyId="party-anthropic", displayName="Anthropic", band="link")

  async def test_falls_back_to_the_rail_when_only_the_rail_was_named(self) -> None:
    assert plan_alias(PlanInput(pre=preclean("SHOPIFY* 54983"))).band == "nil"
    assert has(plan_alias(PlanInput(pre=preclean("ZETTLE_*12345"))), displayName="Zettle", kind="rail", band="link")

  async def test_leaves_a_bare_reference_number_unnamed(self) -> None:
    assert has(plan_alias(PlanInput(pre=preclean("100004087691"))), band="nil", displayName=None)


# ── model-reading ───────────────────────────────────────────────────────


def line(**over: Any) -> ReaderLine:
  return ReaderLine(**{"i": 1, "text": "FITTJA MATMA", "amount": 476, "currency": "SEK", "seen_count": 1, "company_count": 1, "candidates": [], **over})


@dataclass
class _Result:
  value: Any
  model: str = "haiku-test"
  usage: AiUsage | None = None


class _FakeAi:
  def __init__(self, value: Any = None, error: Exception | None = None) -> None:
    self.value, self.error, self.calls = value, error, 0

  async def generate_structured(self, _request: Any) -> Any:
    self.calls += 1
    if self.error:
      raise self.error
    return _Result(self.value)


class TestIsGrounded:
  async def test_accepts_a_name_that_shares_a_token_with_the_line_also_a_truncated_one(self) -> None:
    assert is_grounded("Fittja Matmarknad", "FITTJA MATMA") is True
    assert is_grounded("Squarespace", "SQSP WORKSP") is False
    assert is_grounded("Kronans Apotek", "KRONANS APOTEK AB") is True
    assert is_grounded("Booking.com", "BKG HOTEL AT BOOKING C") is True

  async def test_accepts_an_offered_candidate_or_the_rail_by_name(self) -> None:
    assert is_grounded("Anthropic", "xyz", [ReaderCandidate(id="p1", name="Anthropic")]) is True
    assert is_grounded("Klarna", "xyz", [], "Klarna") is True

  async def test_rejects_a_name_borrowed_from_elsewhere(self) -> None:
    assert is_grounded("Anna Exempel", "+46701740605") is False


class TestParseReading:
  async def test_drops_an_ungrounded_name_and_lowers_the_confidence(self) -> None:
    item = {"i": 1, "pick": None, "counterpart": "Anna Exempel", "kind": "person", "rail": None, "country": None, "what": None, "confidence": "medium"}
    r = parse_reading(item, line(text="+46701740605"), "m")
    assert r is not None and (r.counterpart, r.grounded, r.confidence, r.kind) == (None, False, "low", "unsure")

  async def test_keeps_a_pick_only_when_it_is_one_of_the_offered_candidates(self) -> None:
    ln = line(text="Anthropic, PBC", candidates=[ReaderCandidate(id="p1", name="Anthropic")])
    base = {"i": 1, "counterpart": "Anthropic", "kind": "merchant", "rail": None, "country": "US", "what": None, "confidence": "high"}
    picked = parse_reading({**base, "pick": "p1"}, ln, "m")
    unknown = parse_reading({**base, "pick": "p9"}, ln, "m")
    assert picked is not None and picked.pick == "p1"
    assert unknown is not None and unknown.pick is None

  async def test_ignores_a_reading_for_another_line(self) -> None:
    assert parse_reading({"i": 2, "counterpart": "X", "kind": "merchant", "confidence": "high"}, line(), "m") is None


class TestReadCounterparts:
  async def test_maps_readings_back_by_line_number_and_survives_a_failed_batch(self) -> None:
    ai = _FakeAi(
      {
        "items": [
          {
            "i": 1,
            "pick": None,
            "counterpart": "Fittja Matmarknad",
            "kind": "merchant",
            "rail": None,
            "country": "SE",
            "what": "Livsmedel",
            "confidence": "medium",
          }
        ]
      }
    )
    out = await read_counterparts([line()], ai)  # type: ignore[arg-type]
    assert (out[1].counterpart, out[1].confidence, out[1].model) == ("Fittja Matmarknad", "medium", "haiku-test")
    assert len(await read_counterparts([line()], _FakeAi(error=RuntimeError("boom")))) == 0  # type: ignore[arg-type]

  async def test_names_the_lines_of_a_failed_batch_and_only_those_so_the_caller_can_leave_them_unread(self) -> None:
    class FirstBatchFails(_FakeAi):
      async def generate_structured(self, request: Any) -> Any:
        self.error = RuntimeError("Bedrock 503") if self.calls == 0 else None
        return await super().generate_structured(request)

    item = {"i": 21, "pick": None, "counterpart": "Fittja Matmarknad", "kind": "merchant", "rail": None, "country": None, "what": None, "confidence": "high"}
    failed: set[int] = set()
    out = await read_counterparts([line(i=k + 1) for k in range(25)], FirstBatchFails({"items": [item]}), failed)  # type: ignore[arg-type]
    assert sorted(failed) == list(range(1, 21))
    assert list(out) == [21]


class TestVerifyCounterparts:
  async def test_returns_a_verdict_per_line_and_unsure_for_anything_else(self) -> None:
    ai = _FakeAi({"items": [{"i": 1, "verdict": "yes"}, {"i": 2, "verdict": "maybe"}]})
    out = await verify_counterparts([VerifyLine(1, "a", "A"), VerifyLine(2, "b", "B")], ai)  # type: ignore[arg-type]
    assert (out[1], out[2]) == ("yes", "unsure")


# ── directory ───────────────────────────────────────────────────────────


class TestMatchSeedText:
  async def test_matches_whole_tokens_longest_pattern_first(self) -> None:
    names = [
      match_seed_text(t) for t in ("APPLE.COM/BILL 866-712-7753", "GOOGLE WORKSPACE DILEN", "GOOGLE*CLOUD X6VXKX", "Slack Technologies", "Kortköp 260810 SL")
    ]
    assert [n.name if n else None for n in names] == ["Apple", "Google Workspace", "Google Cloud", "Slack", "SL"]

  async def test_does_not_fire_on_a_fragment_inside_another_word(self) -> None:
    slack = match_seed_text("SLACK")
    assert slack is None or slack.name != "SL"
    assert match_seed_text("ICAROS AB") is None


class TestMatchSeed:
  async def test_settles_a_giro_number_outright(self) -> None:
    hit = match_seed(preclean("1655882244684 DBT.5050-1055 SKATTEVERK 144 240 1655882244684 350 Exempelbolaget AB"))
    assert hit is not None and (hit.name, hit.kind, hit.confidence, hit.key) == ("Skatteverket", "authority", 0.98, "bg:5050-1055")

  async def test_tries_the_sub_merchant_of_a_facilitator_string_first(self) -> None:
    hit = match_seed(preclean("PAYPAL *LINKEDIN,35314369001,GB Kortköp"))
    assert hit is not None and hit.name == "LinkedIn"
    assert match_seed(preclean("K*SODASTREAM")) is None

  async def test_reads_the_payment_file_payee_fragment(self) -> None:
    hit = match_seed(preclean("642270007400255 DBT.1202407 LÄNSFÖRSÄKRI 144 240 642270007400255"))
    assert hit is not None and hit.name == "Länsförsäkringar"

  async def test_names_the_rail_as_counterpart_cases(self) -> None:
    for raw in ("FACEBK *EG3BLLVQF2", "BKG*BOOKING.COM HOTEL K3667 Kortköp/uttag", "Hotel at Booking.com K3667 Kortköp/uttag"):
      hit = match_seed(preclean(raw))
      assert hit is not None
    assert [
      match_seed(preclean(r)).name for r in ("FACEBK *EG3BLLVQF2", "BKG*BOOKING.COM HOTEL K3667 Kortköp/uttag", "Hotel at Booking.com K3667 Kortköp/uttag")
    ] == [  # type: ignore[union-attr]
      "Meta",
      "Booking.com",
      "Booking.com",
    ]


async def directory_row(session: AsyncSession, key: str, name: str, *, country: str | None = None, logo: str | None = None) -> None:
  await session.execute(
    text("""
      INSERT INTO counterparty_directory (directory_key, display_name, kind, country, logo_domain, source, company_count, confidence)
      VALUES (:k, :n, 'merchant', :country, :logo, 'promoted', 2, 0.9)
    """),
    {"k": key, "n": name, "country": country, "logo": logo},
  )


class TestLookupDirectory:
  async def test_falls_through_to_the_promoted_table_with_the_most_specific_key_first(self, session: AsyncSession) -> None:
    pre = preclean("Kortköp 260202 SOMEBRAND.COM")
    assert "domain:somebrand.com" in directory_keys_for(pre)
    await directory_row(session, pre.alias_key, "Somebrand (alias)")
    await directory_row(session, "domain:somebrand.com", "Somebrand", country="SE", logo="somebrand.com")
    hit = await lookup_directory(session, pre)
    assert hit is not None and (hit.name, hit.key, hit.source) == ("Somebrand", "domain:somebrand.com", "promoted")


async def live_alias(session: AsyncSession, company_id: UUID, key: str, name: str | None, *, band: str = "link") -> None:
  await session.execute(
    text("""
      INSERT INTO counterparty_aliases (company_id, alias_key, sample_text, display_name, kind, source, confidence, band)
      VALUES (:c, :k, :k, :n, 'merchant', 'model', 0.85, :band)
    """),
    {"c": company_id, "k": key, "n": name, "band": band},
  )


async def data_choice(session: AsyncSession, company_id: UUID, key: str, enabled: bool) -> None:
  await session.execute(
    text("INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, :k, :e)"), {"c": company_id, "k": key, "e": enabled}
  )


class TestPromoteIfShared:
  async def test_promotes_only_when_two_companies_produced_the_same_reading_never_a_person(self, session: AsyncSession) -> None:
    owner = await insert_user(session)
    a, b = await insert_company(session, owner), await insert_company(session, owner)
    await live_alias(session, a, "railway", "Railway")
    await live_alias(session, b, "railway", "Railway")
    assert await promote_if_shared(session, PromotionCandidate("railway", "Railway", "merchant", None, "US", None)) is True
    row = (await session.execute(text("SELECT company_count, source FROM counterparty_directory WHERE directory_key = 'railway'"))).one()
    assert (row.company_count, row.source) == (2, "promoted")
    assert await promote_if_shared(session, PromotionCandidate("anna", "Anna", "person", None, None, None)) is False
    await live_alias(session, a, "x", "X")
    assert await promote_if_shared(session, PromotionCandidate("x", "X", "merchant", None, None, None)) is False


class TestPromoteIfSharedCountsOnlyCompaniesThatPool:
  """Inställningar, Datadelning och AI."""

  CANDIDATE = PromotionCandidate("railway", "Railway", "merchant", None, "US", None)

  @pytest_asyncio.fixture
  async def pair(self, session: AsyncSession) -> tuple[UUID, UUID]:
    owner = await insert_user(session)
    a, b = await insert_company(session, owner), await insert_company(session, owner)
    for company_id in (a, b):
      await live_alias(session, company_id, "railway", "Railway")
    return a, b

  async def promoted_count(self, session: AsyncSession) -> int | None:
    return (await session.execute(text("SELECT company_count FROM counterparty_directory WHERE directory_key = 'railway'"))).scalar_one_or_none()

  async def test_does_not_promote_when_one_of_the_two_companies_opted_out(self, session: AsyncSession, pair: tuple[UUID, UUID]) -> None:
    await data_choice(session, pair[1], "data:pooling", False)
    assert await promote_if_shared(session, self.CANDIDATE) is False
    assert await self.promoted_count(session) is None

  async def test_promotes_nothing_when_the_opt_outs_cannot_be_read(
    self, session: AsyncSession, pair: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def down(session: AsyncSession, _company_ids: Any) -> set[str]:
      await session.execute(text("SELECT no_such_column FROM company_capability_config"))
      return set()

    monkeypatch.setattr(workspace_service, "companies_with_pooling_off", down)
    assert await promote_if_shared(session, self.CANDIDATE) is False
    assert await self.promoted_count(session) is None

  async def test_does_not_count_a_sandbox_company(self, session: AsyncSession, pair: tuple[UUID, UUID]) -> None:
    """Its seeded demo texts must not make a reading shared."""
    await session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, is_sandbox) SELECT created_by, id, true FROM companies WHERE id = :c
        ON CONFLICT (company_id) DO UPDATE SET is_sandbox = true
      """),
      {"c": pair[1]},
    )
    assert await promote_if_shared(session, self.CANDIDATE) is False
    assert await self.promoted_count(session) is None

  async def test_promotes_when_both_pool(self, session: AsyncSession, pair: tuple[UUID, UUID]) -> None:
    assert await promote_if_shared(session, self.CANDIDATE) is True
    assert await self.promoted_count(session) == 2


# ── run ─────────────────────────────────────────────────────────────────


class TestResolverMode:
  async def test_is_act_unless_switched_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "COUNTERPARTY_RESOLVER_MODE", "")
    assert resolver_mode() == "act"
    monkeypatch.setattr(settings, "COUNTERPARTY_RESOLVER_MODE", "off")
    assert resolver_mode() == "off"


class TestGroupStrings:
  async def test_groups_transactions_by_alias_key_with_counts_and_the_average_amount(self) -> None:
    g = group_strings(
      [
        {"id": "t1", "original_description": "ANTHROPIC* CLAUDE SUB", "description": None, "amount": -200, "currency": "SEK", "merchant_name": None},
        {
          "id": "t2",
          "original_description": "ANTHROPIC* CLAUDE SUB",
          "description": "renamed by user",
          "amount": -220,
          "currency": "SEK",
          "merchant_name": None,
        },
        {"id": "t3", "original_description": None, "description": "Lön Anna Juni", "amount": -20000, "currency": "SEK", "merchant_name": None},
        {"id": "t4", "original_description": None, "description": "", "amount": -1, "currency": "SEK", "merchant_name": None},
      ]
    )
    assert len(g) == 2
    anthropic = next(x for x in g.values() if x.raw.startswith("ANTHROPIC"))
    assert (anthropic.tx_ids, anthropic.count, anthropic.amount_abs) == (["t1", "t2"], 2, Decimal(420))


class TestCandidatesFor:
  async def test_offers_register_parties_that_share_a_token_most_overlap_first_at_most_five(self) -> None:
    parties = [
      {"id": "a", "display_name": "Anthropic", "alias_keys": [], "status": "confirmed"},
      {"id": "b", "display_name": "Anthropic Ireland Ltd", "alias_keys": [], "status": "suggested"},
      {"id": "c", "display_name": "Dustin Sverige AB", "alias_keys": [], "status": "confirmed"},
      {"id": "d", "display_name": "Hotel at Booking.com", "alias_keys": [], "status": "suggested"},
      {"id": "e", "display_name": "Utlägg Sabis", "alias_keys": [], "status": "suggested"},
    ]
    assert [x.party_id for x in candidates_for("Anthropic, PBC", parties)] == ["a", "b"]
    assert candidates_for("100004087691", parties) == []
    # A shared generic word is not a resemblance.
    assert candidates_for("HOTEL HANSSON", parties) == []
    assert candidates_for("Utlägg Nam", parties) == []


async def bank_tx(session: AsyncSession, company_id: UUID, user_id: UUID, original: str, amount: int, description: str | None = None) -> None:
  tx = await insert_transaction(
    session, company_id, user_id, amount=amount, transaction_date=(datetime.now(UTC) - timedelta(days=3)).date(), description=description or original
  )
  # description is NOT NULL here (the TS mock passed null): the bank text stands in, which keys the same.
  await session.execute(
    text("UPDATE transactions SET original_description = :o, description = :d WHERE id = :id"), {"o": original, "d": description or original, "id": tx}
  )


async def inserted_aliases(session: AsyncSession, company_id: UUID) -> dict[str, dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM counterparty_aliases WHERE company_id = :c AND source <> 'person' AND model IS NULL"), {"c": company_id})
  return {r["sample_text"]: dict(r) for r in rows.mappings()}


class TestResolveCompanyCounterparts:
  @pytest.fixture(autouse=True)
  def _no_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_module.model_reading, "reader_available", lambda: False)

  async def test_writes_one_alias_per_new_string_from_the_anchors_and_the_directory_without_a_model(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    for original, amount in (
      ("Kortköp 260828 KRONANS APOTEK AB", -475),
      ("SQSP  WORKSP", -92),
      ("Lön Anna Juni Överföring via internet", -20654),
      ("ALREADY DONE AB", -10),
    ):
      await bank_tx(session, company, user.id, original, amount)
    # The fourth string is already resolved.
    await live_alias(session, company, "already done", "Already Done")
    squarespace = await insert_party(session, company, user.id, display_name="Squarespace", status="confirmed")

    summary = await resolve_company_counterparts(session, company, use_model=False)
    assert (summary.strings, summary.already_resolved, summary.planned, summary.written) == (4, 1, 3, 3)
    assert summary.by_band == {"link": 2, "tentative": 0, "nil": 1}
    assert summary.model_lines == 0

    by_text = await inserted_aliases(session, company)
    del by_text["already done"]
    assert len(by_text) == 3
    kronans = by_text["Kortköp 260828 KRONANS APOTEK AB"]
    assert (kronans["source"], kronans["display_name"], kronans["band"], kronans["company_id"]) == ("directory", "Kronans Apotek", "link", company)
    sq = by_text["SQSP  WORKSP"]
    assert (sq["source"], sq["display_name"], sq["party_id"], sq["band"]) == ("directory", "Squarespace", squarespace, "link")
    lon = by_text["Lön Anna Juni Överföring via internet"]
    assert (lon["kind"], lon["band"], lon["display_name"]) == ("payroll", "nil", None)

  async def test_links_a_text_the_company_booked_before_to_its_own_party_without_the_model(self, session: AsyncSession, company: UUID, user: User) -> None:
    await bank_tx(session, company, user.id, "Kontorsplatser Oktober", -12000, description="Kontorsplatser Oktober")
    party = await insert_party(
      session, company, user.id, display_name="Kontorsplatser i Stockholm AB", alias_keys=[ledger_key("Kontorsplatser Oktober")], status="confirmed"
    )
    summary = await resolve_company_counterparts(session, company, use_model=False)
    assert summary.by_source.get("ledger") == 1
    assert summary.model_lines == 0
    [row] = (await inserted_aliases(session, company)).values()
    assert (row["party_id"], row["display_name"], row["source"], row["band"]) == (party, "Kontorsplatser i Stockholm AB", "ledger", "link")

  async def test_reads_the_whole_register_past_the_old_row_cap_so_the_last_party_still_links(self, session: AsyncSession, company: UUID, user: User) -> None:
    """The TS case pages past PostgREST's 1000 rows; the read here is one statement, whose old cap was 5000."""
    await bank_tx(session, company, user.id, "Kontorsplatser Oktober", -12000, description="Kontorsplatser Oktober")
    await session.execute(
      text("""
        INSERT INTO parties (id, company_id, user_id, display_name, status)
        SELECT CAST(lpad(to_hex(n), 32, '0') AS uuid), :c, :u, 'Bolag ' || n, 'confirmed' FROM generate_series(1, 5000) n
      """),
      {"c": company, "u": user.id},
    )
    party = await insert_party(
      session, company, user.id, display_name="Kontorsplatser i Stockholm AB", alias_keys=[ledger_key("Kontorsplatser Oktober")], status="confirmed"
    )
    await resolve_company_counterparts(session, company, use_model=False)
    [row] = (await inserted_aliases(session, company)).values()
    assert (row["party_id"], row["source"], row["band"]) == (party, "ledger", "link")

  async def test_returns_early_when_every_string_already_has_a_live_alias(self, session: AsyncSession, company: UUID, user: User) -> None:
    await bank_tx(session, company, user.id, "SQSP  WORKSP", -92)
    await live_alias(session, company, "sqsp worksp", "Squarespace")
    summary = await resolve_company_counterparts(session, company, use_model=False)
    assert (summary.strings, summary.already_resolved, summary.planned, summary.written) == (1, 1, 0, 0)
    assert list(await inserted_aliases(session, company)) == ["sqsp worksp"]


class TestResolveCompanyCounterpartsWithTheModel:
  """The model rung: run-model-failure.test.ts (accounted#115), and the company's own data choices at the pin."""

  SALARY = "Lön Anna Juni Överföring via internet"

  @pytest.fixture
  def ai(self, monkeypatch: pytest.MonkeyPatch) -> _FakeAi:
    fake = _FakeAi(
      {
        "items": [
          {"i": 1, "pick": None, "counterpart": "Fittja Matmarknad", "kind": "merchant", "rail": None, "country": None, "what": None, "confidence": "high"}
        ]
      }
    )
    monkeypatch.setattr(run_module.model_reading, "reader_available", lambda: True)
    monkeypatch.setattr(run_module.model_reading, "get_ai_service", lambda: fake)
    return fake

  async def test_stores_no_alias_for_the_strings_it_could_not_read_counts_them_and_reports_the_company(
    self, session: AsyncSession, company: UUID, user: User, ai: _FakeAi, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ai.error = RuntimeError("Bedrock 503")
    errors: list[tuple[Any, ...]] = []
    monkeypatch.setattr(run_module._log, "error", lambda *args: errors.append(args))
    await bank_tx(session, company, user.id, "FITTJA MATMA", -476)
    await bank_tx(session, company, user.id, self.SALARY, -20654)

    summary = await resolve_company_counterparts(session, company)

    assert ai.calls == 1
    assert (summary.strings, summary.model_lines, summary.model_failed, summary.planned, summary.written) == (2, 1, 1, 1, 1)
    # Only the salary line, which needed no model, gets its (nil) alias. The card memo has none, so the next run reads
    # it again.
    assert list(await inserted_aliases(session, company)) == [self.SALARY]
    assert errors == [
      (
        "counterpart model reading failed; the strings stay unresolved for the next run",
        {"companyId": str(company), "modelFailed": 1, "modelLines": 1},
      )
    ]

  async def test_a_company_that_switched_ai_off_gets_every_rung_but_the_model(self, session: AsyncSession, company: UUID, user: User, ai: _FakeAi) -> None:
    await data_choice(session, company, "ai", False)
    await bank_tx(session, company, user.id, "FITTJA MATMA", -476)
    summary = await resolve_company_counterparts(session, company)
    assert (ai.calls, summary.model_lines, summary.written) == (0, 0, 1)

  @pytest.mark.parametrize(("pools", "promoted"), [(True, 1), (False, 0)])
  async def test_offers_a_reading_to_the_shared_directory_only_when_the_company_pools(
    self, session: AsyncSession, company: UUID, user: User, ai: _FakeAi, monkeypatch: pytest.MonkeyPatch, pools: bool, promoted: int
  ) -> None:
    offered: list[str] = []

    async def promote(_session: AsyncSession, c: PromotionCandidate) -> bool:
      offered.append(c.display_name)
      return True

    monkeypatch.setattr(run_module, "promote_if_shared", promote)
    if not pools:
      await data_choice(session, company, "data:pooling", False)
    await bank_tx(session, company, user.id, "FITTJA MATMA", -476)
    summary = await resolve_company_counterparts(session, company)
    assert (summary.promoted, offered) == (promoted, ["Fittja Matmarknad"] * promoted)
