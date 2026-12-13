"""Port of lib/bookkeeping/__tests__/counterparty-templates.test.ts (189 cases).

Accounted's cases queued template rows and write results into supabase mocks; these run against real Postgres. A
queued row is inserted into categorization_templates (counterparty_db.insert_template), a queued write error is a
database refusal (a temporary trigger), and what a case read off the mock (an insert payload, an update payload, the
number of reads) is read back from the table or from a recording wrapper around the lookup. Owner stubs (ledger's
currency and dimension helpers, documents' normalizeMerchantName and levenshteinDistance) are faked with their TS
bodies while they are stubs (counterparty_fakes).

The head cases (f55bc8614) the old-pin port does not answer are strict xfails on counterparty-templates.ts until
bookkeeping.delta.19 closes (catalogue cases also on booking-templates.ts and category-mapping.ts, bookkeeping.delta.18).
Head-only names (mapping_pattern_names_counterparty, pattern_replay_plan, reference_free_key, verifikat_template_shape,
the booked_on_template_id option) are read off the module by name; a TS result object is read by its camelCase key
or its snake_case attribute, whichever the owner's port gives. Cases that go through the booking door's
reconcileRcBasisWithCostLines wait for rc-basis-reconcile.ts (bookkeeping.api.15) as needs_stub.
"""

import importlib
import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import counterparty_templates as ct
from api.bookkeeping.booking_templates import build_mapping_result_from_template, find_matching_templates, get_template_by_id
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.counterparty_templates import (
  CounterpartyTemplateMatch,
  TemplateUpsertParams,
  build_mapping_result_from_counterparty_template,
  calculate_confidence,
  find_counterparty_template,
  insert_or_update_template,
  names_counterparty,
  normalize_counterparty_name,
  populate_templates_from_sie_vouchers,
  resolve_source,
  upsert_counterparty_template,
)
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.money import round_ore
from api.reports.service import ACCOUNT_RUTA
from api.tests.bookkeeping.counterparty_db import insert_template, refuse_template_writes, template_row, template_rows
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_categorization_template, make_sie_voucher, make_transaction
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from api.transactions.external_id import FALLBACK_DESCRIPTION
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

COUNTERPARTY_HEAD = behind_pin("files", "src/lib/bookkeeping/counterparty-templates.ts", "counterparty-templates.ts at f55bc8614 (bookkeeping.delta.19)")
BOOKING_TEMPLATES_HEAD = behind_pin("files", "src/lib/bookkeeping/booking-templates.ts", "the f55bc8614 template catalogue")
CATEGORY_HEAD = behind_pin("files", "src/lib/bookkeeping/category-mapping.ts", "category-mapping.ts at f55bc8614")
# chartVatTreatmentsOf is vat-entries.ts at f55bc8614 (bookkeeping.delta.23): a case with a real chart waits for it too.
VAT_ENTRIES_HEAD = behind_pin("files", "src/lib/bookkeeping/vat-entries.ts", "chartVatTreatmentsOf (bookkeeping.delta.23)")
RC_BASIS_RECONCILE = "api.bookkeeping.rc_basis_reconcile.reconcile_rc_basis_with_cost_lines (bookkeeping.api.15)"


def _reconcile_rc_basis_with_cost_lines(result: Any, chart: Any) -> Any:
  return importlib.import_module("api.bookkeeping.rc_basis_reconcile").reconcile_rc_basis_with_cost_lines(result, chart)


def _chart_of(codes: dict[str, str | tuple[str, float]]) -> Any:
  """The company's momskoder: account -> momskod, or (momskod, momssats)."""
  return chart_vat_treatments_of(
    [
      {
        "account_number": account,
        "default_vat_treatment": code[0] if isinstance(code, tuple) else code,
        "default_vat_rate": code[1] if isinstance(code, tuple) else None,
      }
      for account, code in codes.items()
    ]
  )


def _sie_lines(lines: list[tuple[str, Any]]) -> list[dict[str, Any]]:
  return [{"account": account, "amount": amount} for account, amount in lines]


def _field(value: Any, camel: str) -> Any:
  """A field of a TS result object: its camelCase key, or the snake_case key or attribute of the owner's port."""
  snake = re.sub(r"(?<!^)([A-Z])", r"_\1", camel).lower()
  if isinstance(value, dict):
    return value[camel] if camel in value else value[snake]
  return getattr(value, snake)


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> Seeded:
  return await seed_company(session)


def _match(template: dict[str, Any], confidence: float, method: Any = "exact_alias") -> CounterpartyTemplateMatch:
  return CounterpartyTemplateMatch(template, method, confidence)


def _find(result: Any, account: str) -> Any:
  return next((line for line in result["vat_lines"] if line["account_number"] == account), None)


def _triples(result: Any) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in result["vat_lines"]]


def _sums(tx: Any, result: Any) -> tuple[Decimal, Decimal]:
  lines = build_transaction_entry_lines(tx, result)
  return (
    round_ore(sum((Decimal(str(line["debit_amount"])) for line in lines), Decimal(0))),
    round_ore(sum((Decimal(str(line["credit_amount"])) for line in lines), Decimal(0))),
  )


def _line(lines: list[dict[str, Any]], account: str) -> dict[str, Any] | None:
  return next((line for line in lines if line["account_number"] == account), None)


# ── Normalization ──────────────────────────────────────────


class TestNormalizeCounterpartyName:
  def test_strips_kortkop_prefix(self) -> None:
    assert normalize_counterparty_name("KORTKÖP ICA MAXI") == "ica maxi"

  def test_strips_swish_prefix(self) -> None:
    assert normalize_counterparty_name("SWISH ANDERS JOHANSSON") == "anders johansson"

  def test_strips_bankgiro_prefix(self) -> None:
    assert normalize_counterparty_name("BANKGIRO TELIA SVERIGE AB") == "telia sverige"

  def test_strips_autogiro_prefix(self) -> None:
    assert normalize_counterparty_name("AUTOGIRO FOLKSAM") == "folksam"

  def test_strips_trailing_dates_yyyymmdd(self) -> None:
    assert normalize_counterparty_name("ICA MAXI 20240615") == "ica maxi"

  def test_strips_trailing_dates_yyyy_mm_dd(self) -> None:
    assert normalize_counterparty_name("TELIA 2024-06-15") == "telia"

  def test_strips_inline_dates(self) -> None:
    assert normalize_counterparty_name("SPOTIFY 20240615 PREMIUM") == "spotify premium"

  def test_strips_invoice_references(self) -> None:
    assert normalize_counterparty_name("LEVERANTÖR F2024001") == "leverantör"

  def test_strips_trailing_digit_sequences(self) -> None:
    assert normalize_counterparty_name("CLAS OHLSON 12345") == "clas ohlson"

  def test_strips_swedish_company_suffixes(self) -> None:
    assert normalize_counterparty_name("SPOTIFY AB") == "spotify"

  def test_handles_combined_prefixes_and_dates(self) -> None:
    assert normalize_counterparty_name("KORTKÖP TELIA SVERIGE AB 20240615") == "telia sverige"

  def test_preserves_meaningful_content(self) -> None:
    assert normalize_counterparty_name("HEMKÖP LINNÉ") == "hemköp linné"

  def test_collapses_trailing_personal_initials_and_month_labels_to_one_merchant(self) -> None:
    assert normalize_counterparty_name("ngrok JW") == "ngrok"
    assert normalize_counterparty_name("Ngrok Mars") == "ngrok"
    assert normalize_counterparty_name("SPOTIFY januari") == "spotify"
    assert normalize_counterparty_name("ICA MAXI AK") == "ica maxi"

  def test_does_not_strip_multi_letter_trailing_words_or_3_letter_brands(self) -> None:
    assert normalize_counterparty_name("SWISH ANDERS JOHANSSON") == "anders johansson"
    assert normalize_counterparty_name("NORDEA SEB") == "nordea seb"  # SEB is 3 chars: kept
    assert normalize_counterparty_name("KLARNA") == "klarna"  # single token kept

  def test_reduces_card_network_descriptors_to_the_merchant_segment(self) -> None:
    assert normalize_counterparty_name("ANTHROPIC* CLAUDE SUB SAN FRANCISCO") == "anthropic"
    assert normalize_counterparty_name("ANTHROPIC*CLAUDE SUB +14155551234") == "anthropic"
    assert normalize_counterparty_name("AMZN MKTP SE*A12B34CD5") == "amzn mktp"

  def test_keeps_the_merchant_after_the_star_for_processor_descriptors(self) -> None:
    assert normalize_counterparty_name("PAYPAL *SPOTIFY") == "spotify"
    assert normalize_counterparty_name("SQ *BLUE BOTTLE COFFEE") == "blue bottle coffee"
    assert normalize_counterparty_name("KLARNA*BOOZT FASHION") == "boozt fashion"


# ── Confidence ─────────────────────────────────────────────


class TestCalculateConfidence:
  def test_returns_about_0_45_for_occurrence_count_1(self) -> None:
    assert calculate_confidence(1) == pytest.approx(Decimal("0.45"), abs=Decimal("0.05"))

  def test_grows_logarithmically(self) -> None:
    c1, c5, c10 = calculate_confidence(1), calculate_confidence(5), calculate_confidence(10)
    assert c5 > c1
    assert c10 > c5
    assert c10 - c5 < c5 - c1  # growth slows down

  def test_caps_at_0_95(self) -> None:
    assert calculate_confidence(100) == Decimal("0.95")
    assert calculate_confidence(1000) == Decimal("0.95")

  def test_never_exceeds_0_95(self) -> None:
    for i in range(1, 51):
      assert calculate_confidence(i) <= Decimal("0.95")


# ── Lookup ─────────────────────────────────────────────────


def _bank_line(text_: str) -> dict[str, Any]:
  return make_transaction(merchant_name=None, description=text_, original_description=text_)


@pytest.mark.asyncio
class TestFindCounterpartyTemplate:
  async def test_returns_none_for_transaction_without_merchant_name(self, session: AsyncSession, company: Seeded) -> None:
    tx = make_transaction(merchant_name=None, description="", original_description=None)
    assert await find_counterparty_template(session, company.company_id, tx) is None

  async def test_returns_exact_alias_match_with_full_confidence(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, confidence=Decimal("0.8"), counterparty_aliases=["telia sverige ab"])
    result = await find_counterparty_template(session, company.company_id, make_transaction(merchant_name="Telia Sverige AB"))
    assert result is not None
    assert result.match_method == "exact_alias"
    assert result.confidence == 0.8

  async def test_falls_through_to_exact_normalized_when_alias_misses(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_name="telia", confidence=Decimal("0.8"), counterparty_aliases=["telia ab"])
    result = await find_counterparty_template(session, company.company_id, make_transaction(merchant_name="Telia"))
    assert result is not None
    assert result.match_method == "exact_normalized"
    assert result.confidence == pytest.approx(0.76, abs=0.05)  # 0.8 * 0.95

  async def test_falls_through_to_fuzzy_match_within_levenshtein_threshold(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_name="telia", confidence=Decimal("0.8"), counterparty_aliases=["telia ab"])
    # "teliq" has Levenshtein distance 1 from "telia"
    result = await find_counterparty_template(session, company.company_id, make_transaction(merchant_name="Teliq"))
    assert result is not None
    assert result.match_method == "fuzzy"
    assert 0 < result.confidence < 0.8

  async def test_returns_none_when_fuzzy_match_exceeds_threshold(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_name="telia", confidence=Decimal("0.8"), counterparty_aliases=["telia ab"])
    assert await find_counterparty_template(session, company.company_id, make_transaction(merchant_name="XXXXX")) is None

  async def test_returns_none_when_no_templates_exist(self, session: AsyncSession, company: Seeded) -> None:
    assert await find_counterparty_template(session, company.company_id, make_transaction(merchant_name="Unknown Company")) is None

  async def test_a_failed_template_read_reads_as_no_match_and_leaves_the_transaction_usable(self, session: AsyncSession, company: Seeded) -> None:
    # Extra (no TS counterpart): the TS read `data` and ignored the error, so a failed read matched nothing.
    await insert_template(session, company.company_id, confidence=Decimal("0.8"))
    await session.execute(text("ALTER TABLE categorization_templates RENAME TO categorization_templates_gone"))
    assert await find_counterparty_template(session, company.company_id, make_transaction(merchant_name="Telia Sverige AB")) is None
    assert await ct.load_counterparty_template_match(session, company.company_id, str(uuid4())) is None
    await session.execute(text("ALTER TABLE categorization_templates_gone RENAME TO categorization_templates"))
    assert len(await template_rows(session, company.company_id)) == 1

  async def test_anchors_identity_on_original_description(self, session: AsyncSession, company: Seeded) -> None:
    # Era-stability: templates learned from the full bank string must match the stripped working title.
    full = "SPOTIFY AB Kortköp"
    await insert_template(
      session,
      company.company_id,
      counterparty_name=normalize_counterparty_name(full),
      confidence=Decimal("0.8"),
      counterparty_aliases=[full.lower()],
      occurrence_count=1,
    )
    tx = make_transaction(merchant_name=None, description="SPOTIFY AB", original_description=full)
    result = await find_counterparty_template(session, company.company_id, tx)
    assert result is not None
    assert result.match_method == "exact_alias"

  async def test_token_subset_matches_a_template_token_buried_in_a_card_descriptor(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_name="claude", confidence=Decimal("0.8"), counterparty_aliases=["claude dec"])
    result = await find_counterparty_template(session, company.company_id, _bank_line("ANTHROPIC* CLAUDE SUB SAN FRANCISCO"))
    assert result is not None
    assert result.match_method == "token_subset"
    assert result.confidence == pytest.approx(0.68, abs=0.005)  # 0.8 * 0.85

  async def test_token_subset_matches_a_card_core_descriptor_against_a_legacy_splintered_template(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(
      session, company.company_id, counterparty_name="anthropic claude sub san francisco", confidence=Decimal("0.7"), counterparty_aliases=[]
    )
    result = await find_counterparty_template(session, company.company_id, _bank_line("ANTHROPIC*CLAUDE SUB LONDON"))
    assert result is not None
    assert result.match_method == "token_subset"

  async def test_suppresses_single_token_matches_without_booking_history(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_name="anders", confidence=Decimal("0.5"), occurrence_count=1, counterparty_aliases=[])
    assert await find_counterparty_template(session, company.company_id, _bank_line("SWISH ANDERS JOHANSSON")) is None

  async def test_multi_token_agreement_matches_without_an_occurrence_floor(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_name="blue bottle", confidence=Decimal("0.5"), occurrence_count=1, counterparty_aliases=[])
    result = await find_counterparty_template(session, company.company_id, _bank_line("SQ *BLUE BOTTLE COFFEE OAKLAND"))
    assert result is not None
    assert result.match_method == "token_subset"

  async def test_never_token_matches_on_generic_tokens_alone(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_name="sverige", confidence=Decimal("0.9"), counterparty_aliases=[])
    assert await find_counterparty_template(session, company.company_id, make_transaction(merchant_name="IKEA SVERIGE STOCKHOLM")) is None

  async def test_prefers_exact_normalized_over_token_subset(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_name="claude", confidence=Decimal("0.8"), counterparty_aliases=[])
    exact = await insert_template(session, company.company_id, counterparty_name="anthropic", confidence=Decimal("0.8"), counterparty_aliases=[])
    result = await find_counterparty_template(session, company.company_id, _bank_line("ANTHROPIC* CLAUDE SUB SAN FRANCISCO"))
    assert result is not None
    assert result.match_method == "exact_normalized"
    assert result.template["id"] == exact["id"]


def _card_row(name: str) -> dict[str, Any]:
  return make_transaction(merchant_name=None, description=name, original_description=f"{name} Kortköp/uttag")


async def _match_alone(session: AsyncSession, company_id: Any, tx: dict[str, Any], **template: Any) -> CounterpartyTemplateMatch | None:
  """The TS queued one template for the lookup: the company holds that template only."""
  await session.execute(text("DELETE FROM categorization_templates WHERE company_id = :c"), {"c": company_id})
  await insert_template(session, company_id, **template)
  return await find_counterparty_template(session, company_id, tx)


def _learned_from_card(bank_line: str, occurrence_count: int) -> dict[str, Any]:
  return {
    "counterparty_name": normalize_counterparty_name(bank_line),
    "confidence": Decimal("0.8"),
    "occurrence_count": occurrence_count,
    "counterparty_aliases": [],
  }


@pytest.mark.asyncio
class TestWhatSurroundsAMerchantIsNotTheMerchant:
  # SEB and Swedbank end every card row with "Kortköp/uttag", which the key normalizer folds to one word, put the
  # card's own token before it, and the card network pads the city on after the name. In production a template learned
  # from one purchase was offered for every other purchase on that card, and a restaurant in San Francisco was offered
  # the account of a software vendor there.

  @COUNTERPARTY_HEAD
  async def test_does_not_offer_another_merchant_in_the_same_city_however_often_that_one_was_booked(self, session: AsyncSession, company: Seeded) -> None:
    resend = "RESEND                SAN FRANCISCO Kortköp/uttag"
    assert normalize_counterparty_name(resend) == "resend san francisco kortköputtag"
    row = _card_row("BUN MEE               SAN FRANCISCO")

    assert await _match_alone(session, company.company_id, row, **_learned_from_card(resend, 1)) is None
    assert await _match_alone(session, company.company_id, row, **_learned_from_card(resend, 12)) is None

  @COUNTERPARTY_HEAD
  async def test_does_not_offer_the_short_named_merchant_to_the_next_one_in_that_city_either(self, session: AsyncSession, company: Seeded) -> None:
    bun_mee = _learned_from_card("BUN MEE               SAN FRANCISCO Kortköp/uttag", 12)
    assert await _match_alone(session, company.company_id, _card_row("CHEZ PANISSE          SAN FRANCISCO"), **bun_mee) is None

  @COUNTERPARTY_HEAD
  async def test_holds_for_a_city_of_several_words_where_the_shared_words_alone_would_have_been_evidence_enough(
    self, session: AsyncSession, company: Seeded
  ) -> None:
    figma = _learned_from_card("FIGMA                 MOUNTAIN VIEW Kortköp/uttag", 12)
    assert await _match_alone(session, company.company_id, _card_row("BUN MEE               MOUNTAIN VIEW"), **figma) is None

  @COUNTERPARTY_HEAD
  async def test_never_offers_the_first_merchant_a_card_was_used_at_for_the_other_purchases_on_that_card(self, session: AsyncSession, company: Seeded) -> None:
    sl = _learned_from_card("SL              K1631 Kortköp/uttag", 2)
    assert sl["counterparty_name"] == "sl k1631 kortköputtag"

    assert await _match_alone(session, company.company_id, _card_row("Burger King 6008 Burge K1631"), **sl) is None
    # Nor by spelling: next to the shared tail, two short names are a few edits apart.
    assert await _match_alone(session, company.company_id, _card_row("APO AB          K1631"), **sl) is None
    ryde = _learned_from_card("Ryde Sweden AB  K8781 Kortköp/uttag", 12)
    assert await _match_alone(session, company.company_id, _card_row("OK Q8 K8781"), **ryde) is None

  @COUNTERPARTY_HEAD
  async def test_never_counts_a_bare_kort_in_front_of_the_merchant_as_a_shared_name(self, session: AsyncSession, company: Seeded) -> None:
    power = {"counterparty_name": "kort power linkoping 97", "occurrence_count": 1, "counterparty_aliases": []}
    row = make_transaction(merchant_name=None, description="KORT             EKO LINKOPING   97", original_description="KORT             EKO LINKOPING   97")
    assert await _match_alone(session, company.company_id, row, **power) is None

  @COUNTERPARTY_HEAD
  async def test_finds_the_same_merchant_on_another_card_with_or_without_booking_history_behind_it(self, session: AsyncSession, company: Seeded) -> None:
    thomann = _learned_from_card("THOMANN DE SE   K7739 Kortköp/uttag", 1)
    result = await _match_alone(session, company.company_id, _card_row("THOMANN DE SE   K2110"), **thomann)
    assert result is not None
    assert result.match_method == "token_subset"

  async def test_still_finds_the_same_merchant_when_the_rest_of_the_line_differs(self, session: AsyncSession, company: Seeded) -> None:
    spotify = await _match_alone(session, company.company_id, _card_row("SPOTIFY P0A1B2 GÖTEBORG"), **_learned_from_card("SPOTIFY STOCKHOLM Kortköp/uttag", 3))
    assert spotify is not None
    assert spotify.match_method == "token_subset"

    hetzner = {"counterparty_name": "hetzner com", "occurrence_count": 11, "counterparty_aliases": []}
    row = make_transaction(merchant_name=None, description="HETZNER ONLINE GMBH", original_description="HETZNER ONLINE GMBH")
    result = await _match_alone(session, company.company_id, row, **hetzner)
    assert result is not None
    assert result.match_method == "token_subset"


async def _internet_bet_1(session: AsyncSession, company_id: Any, **overrides: Any) -> dict[str, Any]:
  values: dict[str, Any] = {
    "counterparty_name": normalize_counterparty_name("INTERNET BET 1"),
    "counterparty_aliases": ["internet bet 1"],
    "debit_account": "6530",
    "occurrence_count": 1,
    "confidence": calculate_confidence(1),
    **overrides,
  }
  return await insert_template(session, company_id, **values)


@pytest.mark.asyncio
class TestLinesThatNameNoCounterparty:
  # Handelsbanken writes "INTERNET BET <n>" on every internet-bank payment (PostHog PH 118).
  async def test_internet_bet_4_does_not_match_a_template_learned_from_internet_bet_1(self, session: AsyncSession, company: Seeded) -> None:
    await _internet_bet_1(session, company.company_id)
    assert await find_counterparty_template(session, company.company_id, _bank_line("INTERNET BET 4")) is None

  @pytest.mark.parametrize(
    ("label", "text_", "occurrences"),
    [("the same number (exact tier)", "INTERNET BET 1", 1), ("booking history behind the template (token tier)", "INTERNET BET 7", 5)],
  )
  async def test_does_not_match_on_either(self, session: AsyncSession, company: Seeded, label: str, text_: str, occurrences: int) -> None:
    await _internet_bet_1(session, company.company_id, occurrence_count=occurrences, confidence=calculate_confidence(occurrences))
    assert await find_counterparty_template(session, company.company_id, _bank_line(text_)) is None

  async def test_a_real_merchant_behind_the_same_bank_wording_still_matches(self, session: AsyncSession, company: Seeded) -> None:
    insurer = await insert_template(
      session,
      company.company_id,
      counterparty_name="if skadeförsäkring",
      counterparty_aliases=[],
      debit_account="6310",
      occurrence_count=3,
      confidence=calculate_confidence(3),
    )
    # Listed after the insurer with more history: without the guard it would win the token tie on "internet".
    await _internet_bet_1(session, company.company_id, occurrence_count=5)
    result = await find_counterparty_template(session, company.company_id, _bank_line("INTERNET BET 1 IF SKADEFÖRSÄKRING"))
    assert result is not None
    assert result.template["id"] == insurer["id"]
    assert result.match_method == "token_subset"

  async def test_a_card_purchase_with_the_bank_wording_in_front_still_matches(self, session: AsyncSession, company: Seeded) -> None:
    ica = await insert_template(session, company.company_id, counterparty_name="ica maxi", counterparty_aliases=[])
    result = await find_counterparty_template(session, company.company_id, _bank_line("Kortköp 260612 ICA MAXI"))
    assert result is not None
    assert result.template["id"] == ica["id"]
    assert result.match_method == "exact_normalized"


@pytest.mark.parametrize(
  ("text_", "expected"),
  [
    ("INTERNET BET 4", False),
    ("Överföring via internet 5541", False),
    ("Autogiro", False),
    ("INTERNET BET 1 IF SKADEFÖRSÄKRING", True),
    ("Kortköp 260612 ICA MAXI", True),
    ("Telia Sverige AB", True),
  ],
)
def test_names_counterparty(text_: str, expected: bool) -> None:
  assert names_counterparty(text_) is expected


# A mapping rule's merchant pattern is the escaped merchant text (saveUserMappingRule); read back as text it names
# someone or no one (crm#1707).
@pytest.mark.parametrize(
  ("pattern", "expected"),
  [
    ("INSÄTTNING", False),
    ("KORTKÖP", False),
    ("ÖVERFÖRING", False),
    ("BG-BETALNING", False),
    ("Insättning 4455-1234", False),
    ("INSÄTTNING STRIPE", True),
    ("KORTKÖP 260612 ICA MAXI", True),
    ("Test \\(Pty\\) Ltd\\.", True),
  ],
)
@COUNTERPARTY_HEAD
def test_mapping_pattern_names_counterparty(pattern: str, expected: bool) -> None:
  assert ct.mapping_pattern_names_counterparty(pattern) is expected


def _placeholder_template(**overrides: Any) -> dict[str, Any]:
  return {
    "counterparty_name": normalize_counterparty_name(FALLBACK_DESCRIPTION),
    "counterparty_aliases": [FALLBACK_DESCRIPTION.lower()],
    "debit_account": "1930",
    "credit_account": "1931",
    "vat_treatment": None,
    "vat_account": None,
    "occurrence_count": 1,
    "confidence": calculate_confidence(1),
    "source": "user_approved",
    **overrides,
  }


class TestTheTitleTheFeedStoresOnARowWithoutText:
  # The bank feed stores FALLBACK_DESCRIPTION on a row the bank sent no text for. Every such row carries it, so it names
  # no one: a transfer between the company's own accounts booked on one of them (D 1930 / K 1931) was proposed for
  # every later row without text.

  @pytest.mark.parametrize(
    ("text_", "expected"),
    [
      pytest.param(FALLBACK_DESCRIPTION, False, marks=COUNTERPARTY_HEAD),
      pytest.param("OKÄND TRANSAKTION", False, marks=COUNTERPARTY_HEAD),
      pytest.param(" okänd transaktion ", False, marks=COUNTERPARTY_HEAD),
      pytest.param(normalize_counterparty_name(FALLBACK_DESCRIPTION), False, marks=COUNTERPARTY_HEAD),
      ("Okänd transaktion Telia", True),
    ],
  )
  def test_names_counterparty(self, text_: str, expected: bool) -> None:
    assert names_counterparty(text_) is expected

  @pytest.mark.asyncio
  @COUNTERPARTY_HEAD
  async def test_a_template_learned_under_it_is_not_proposed_for_the_next_row_without_text(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, **_placeholder_template())
    assert await find_counterparty_template(session, company.company_id, _bank_line(FALLBACK_DESCRIPTION)) is None

  @pytest.mark.asyncio
  @COUNTERPARTY_HEAD
  async def test_a_counterpart_that_took_it_as_an_alias_is_not_proposed_for_a_row_without_text_either(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_aliases=["telia sverige ab", FALLBACK_DESCRIPTION.lower()])
    assert await find_counterparty_template(session, company.company_id, _bank_line(FALLBACK_DESCRIPTION)) is None

  @pytest.mark.asyncio
  async def test_a_real_counterparty_still_matches_beside_such_a_template(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, **_placeholder_template(occurrence_count=9))
    telia = await insert_template(session, company.company_id)
    result = await find_counterparty_template(session, company.company_id, _bank_line("Telia Sverige AB"))
    assert result is not None
    assert result.template["id"] == telia["id"]


# ── Build MappingResult ────────────────────────────────────


class TestBuildMappingResultFromCounterpartyTemplate:
  def test_builds_correct_mapping_result_for_expense_with_vat(self) -> None:
    template = make_categorization_template(debit_account="6200", credit_account="1930", vat_treatment="standard_25", occurrence_count=10)
    result = build_mapping_result_from_counterparty_template(_match(template, 0.85), make_transaction(amount=-1250), "enskild_firma")
    assert result["debit_account"] == "6200"
    assert result["credit_account"] == "1930"
    assert result["confidence"] == Decimal("0.85")
    assert len(result["vat_lines"]) == 1
    assert result["vat_lines"][0]["account_number"] == "2641"
    assert result["vat_lines"][0]["debit_amount"] > 0
    assert result["rule"] is None
    assert "telia" in result["description"]
    assert "10 ggr" in result["description"]

  def test_builds_correct_mapping_result_for_expense_without_vat(self) -> None:
    template = make_categorization_template(debit_account="6570", credit_account="1930", vat_treatment=None)
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), make_transaction(amount=-50), "enskild_firma")
    assert result["debit_account"] == "6570"
    assert result["vat_lines"] == []

  def test_builds_correct_mapping_result_for_reverse_charge(self) -> None:
    template = make_categorization_template(debit_account="6540", credit_account="1930", vat_treatment="reverse_charge")
    tx = make_transaction(amount=-5000)
    result = build_mapping_result_from_counterparty_template(_match(template, 0.8), tx, "aktiebolag")
    # #2919: the replay books the complete set, basis pair included.
    assert _triples(result) == [("2645", 1250, 0), ("2614", 0, 1250), ("4535", 5000, 0), ("4598", 0, 5000)]
    debit_sum, credit_sum = _sums(tx, result)
    assert debit_sum == credit_sum
    assert _line(build_transaction_entry_lines(tx, result), "6540")["debit_amount"] == 5000  # type: ignore[index]

  @pytest.mark.needs_stub(RC_BASIS_RECONCILE)
  def test_replays_a_reverse_charge_template_learned_on_a_basis_account_without_a_second_basis_pair(self) -> None:
    template = make_categorization_template(debit_account="4531", credit_account="1930", vat_treatment="reverse_charge")
    # The booking door settles the pair on the debit account (rc-basis-reconcile.ts).
    result = _reconcile_rc_basis_with_cost_lines(
      build_mapping_result_from_counterparty_template(_match(template, 0.8), make_transaction(amount=-5000), "aktiebolag"), {}
    )
    assert [line["account_number"] for line in result["vat_lines"]] == ["2645", "2614"]

  @pytest.mark.needs_stub(RC_BASIS_RECONCILE)
  @VAT_ENTRIES_HEAD
  def test_replays_a_learned_reverse_charge_pair_on_an_account_whose_momskod_reports_ruta_20_24_without_a_second_basis_pair(self) -> None:
    # An SIE-learned purchase on the company's own EU-goods account: the chart's momskod puts 4056 in ruta 20, so
    # 4535/4598 would count it twice (crm#1096).
    template = make_categorization_template(debit_account="4056", credit_account="1930", vat_treatment="reverse_charge")
    match = _match(template, 0.8)
    tx = make_transaction(amount=-5000)
    built = build_mapping_result_from_counterparty_template(match, tx, "aktiebolag")
    chart = _chart_of({"4056": "reverse_charge_eu_goods"})

    result = _reconcile_rc_basis_with_cost_lines(built, chart)
    assert _triples(result) == [("2645", 1250, 0), ("2614", 0, 1250)]
    debit_sum, credit_sum = _sums(tx, result)
    assert debit_sum == credit_sum
    assert _line(build_transaction_entry_lines(tx, result), "4056")["debit_amount"] == 5000  # type: ignore[index]

    # A refund against the same template takes neither pair leg back out.
    refund = _reconcile_rc_basis_with_cost_lines(build_mapping_result_from_counterparty_template(match, make_transaction(amount=5000), "aktiebolag"), chart)
    assert [line["account_number"] for line in refund["vat_lines"]] == ["2645", "2614"]

  @pytest.mark.asyncio
  async def test_learns_an_eu_services_reverse_charge_purchase_and_replays_the_same_lines(self, session: AsyncSession, company: Seeded) -> None:
    # What gnubok_categorize_transaction books for reverse_charge ...
    tx = make_transaction(merchant_name="Google Play", amount=-250, date="2026-09-01")
    booked = dict(build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge", None, None, "eu_services"))
    booked["debit_account"] = "6540"  # account_override
    await upsert_counterparty_template(session, company.company_id, tx, booked, "user_approved")

    # ... is learned as a reverse-charge pair on the cost account ...
    rows = await template_rows(session, company.company_id)
    assert len(rows) == 1
    assert {k: rows[0][k] for k in ("debit_account", "credit_account", "vat_treatment", "vat_account")} == {
      "debit_account": "6540",
      "credit_account": "1930",
      "vat_treatment": "reverse_charge",
      "vat_account": "2645",
    }

    # ... and the next purchase replays fiktiv moms AND the basis pair. The template stores no seller country; its
    # replay is EU services, which is what was booked, so the round trip holds.
    template = make_categorization_template(
      debit_account=rows[0]["debit_account"], credit_account=rows[0]["credit_account"], vat_treatment="reverse_charge", vat_account="2645"
    )
    nxt = build_mapping_result_from_counterparty_template(_match(template, 0.8), make_transaction(merchant_name="Google Play", amount=-250), "aktiebolag")
    assert [line["account_number"] for line in nxt["vat_lines"]] == ["2645", "2614", "4535", "4598"]
    assert [line["account_number"] for line in nxt["vat_lines"]] == [line["account_number"] for line in booked["vat_lines"]]

  @pytest.mark.asyncio
  @COUNTERPARTY_HEAD
  async def test_does_not_learn_a_reverse_charge_purchase_from_outside_the_eu_which_the_pair_would_replay_in_ruta_21(
    self, session: AsyncSession, company: Seeded
  ) -> None:
    tx = make_transaction(merchant_name="Google Play", amount=-250, date="2026-09-01")
    booked = build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge", None, None, "non_eu_services")
    assert "4531" in [line["account_number"] for line in booked["vat_lines"]]
    # The lookup runs (a template it contradicts gives an occurrence back); no template holds the name, so nothing is
    # written (crm#1028).
    await upsert_counterparty_template(session, company.company_id, tx, booked, "user_approved")
    assert await template_rows(session, company.company_id) == []

  @pytest.mark.asyncio
  @pytest.mark.needs_stub(RC_BASIS_RECONCILE)
  async def test_still_learns_a_purchase_booked_straight_on_a_basis_account_which_the_pair_replays_as_booked(
    self, session: AsyncSession, company: Seeded
  ) -> None:
    tx = make_transaction(merchant_name="Upwork", amount=-1000, date="2026-09-01")
    template = get_template_by_id("it_saas_non_eu")
    assert template is not None
    booked = _reconcile_rc_basis_with_cost_lines(build_mapping_result_from_template({**template, "debit_account": "4531"}, tx, "aktiebolag"), {})
    assert [line["account_number"] for line in booked["vat_lines"]] == ["2645", "2614"]
    await upsert_counterparty_template(session, company.company_id, tx, booked, "user_approved")
    [row] = await template_rows(session, company.company_id)
    assert (row["debit_account"], row["vat_treatment"]) == ("4531", "reverse_charge")

  @pytest.mark.asyncio
  @pytest.mark.needs_stub(RC_BASIS_RECONCILE)
  @VAT_ENTRIES_HEAD
  async def test_learns_a_purchase_on_an_account_whose_momskod_reports_ruta_20_24_and_replays_it_without_a_basis_pair(
    self, session: AsyncSession, company: Seeded
  ) -> None:
    chart = _chart_of({"6540": "reverse_charge_eu_services"})
    tx = make_transaction(merchant_name="Google Play", amount=-250, date="2026-09-01")
    category = dict(build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge", None, None, "eu_services"))
    category["debit_account"] = "6540"  # account_override
    booked = _reconcile_rc_basis_with_cost_lines(category, chart)
    assert [line["account_number"] for line in booked["vat_lines"]] == ["2645", "2614"]

    await upsert_counterparty_template(session, company.company_id, tx, booked, "user_approved")
    [row] = await template_rows(session, company.company_id)
    assert (row["debit_account"], row["vat_treatment"]) == ("6540", "reverse_charge")

    template = make_categorization_template(debit_account="6540", credit_account="1930", vat_treatment="reverse_charge")
    nxt = _reconcile_rc_basis_with_cost_lines(
      build_mapping_result_from_counterparty_template(_match(template, 0.8), make_transaction(merchant_name="Google Play", amount=-250), "aktiebolag"),
      chart,
    )
    assert [line["account_number"] for line in nxt["vat_lines"]] == [line["account_number"] for line in booked["vat_lines"]]

  @pytest.mark.asyncio
  @pytest.mark.needs_stub(RC_BASIS_RECONCILE)
  @VAT_ENTRIES_HEAD
  async def test_learns_a_purchase_self_assessed_at_its_accounts_12_and_replays_it_the_same_way(self, session: AsyncSession, company: Seeded) -> None:
    chart = _chart_of({"4057": ("reverse_charge_eu_goods", 0.12)})
    tx = make_transaction(merchant_name="Livsmedel EU", amount=-1000, date="2026-09-01")
    category = dict(build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge"))
    category["debit_account"] = "4057"  # account_override
    booked = _reconcile_rc_basis_with_cost_lines(category, chart)
    assert _triples(booked) == [("2645", 120, 0), ("2624", 0, 120)]

    await upsert_counterparty_template(session, company.company_id, tx, booked, "user_approved")
    [row] = await template_rows(session, company.company_id)
    assert (row["debit_account"], row["vat_treatment"]) == ("4057", "reverse_charge")

    template = make_categorization_template(debit_account="4057", credit_account="1930", vat_treatment="reverse_charge")
    nxt = _reconcile_rc_basis_with_cost_lines(
      build_mapping_result_from_counterparty_template(_match(template, 0.8), make_transaction(merchant_name="Livsmedel EU", amount=-1000), "aktiebolag"),
      chart,
    )
    assert _triples(nxt) == _triples(booked)

  @pytest.mark.asyncio
  @COUNTERPARTY_HEAD
  @BOOKING_TEMPLATES_HEAD
  async def test_books_a_second_supabase_row_on_4531_too_the_first_booking_teaches_no_template_that_would_outrank_the_catalog(
    self, session: AsyncSession, company: Seeded
  ) -> None:
    def row(day: str) -> dict[str, Any]:
      return make_transaction(description="SUPABASE", original_description="SUPABASE", merchant_name=None, amount=-250, date=day)

    def book_from_catalog(tx: dict[str, Any]) -> Any:
      return build_mapping_result_from_template(find_matching_templates(tx, "aktiebolag")[0]["template"], tx, "aktiebolag")

    first = row("2026-09-01")
    first_booking = book_from_catalog(first)
    assert first_booking["template_id"] == "it_saas_non_eu"
    await upsert_counterparty_template(session, company.company_id, first, first_booking, "user_approved")
    assert await template_rows(session, company.company_id) == []

    second_booking = book_from_catalog(row("2026-10-01"))
    assert second_booking["template_id"] == "it_saas_non_eu"
    assert [line["account_number"] for line in second_booking["vat_lines"]] == ["2645", "2614", "4531", "4598"]

  def test_mirrors_the_basis_pair_too_for_a_refund_against_a_reverse_charge_template(self) -> None:
    template = make_categorization_template(debit_account="6540", credit_account="1930", vat_treatment="reverse_charge")
    tx = make_transaction(amount=1000)
    result = build_mapping_result_from_counterparty_template(_match(template, 0.8), tx, "aktiebolag")
    assert result["direction_mismatch"] is True
    assert _triples(result) == [("2645", 0, 250), ("2614", 250, 0), ("4535", 0, 1000), ("4598", 1000, 0)]
    debit_sum, credit_sum = _sums(tx, result)
    assert debit_sum == credit_sum
    assert _line(build_transaction_entry_lines(tx, result), "6540")["credit_amount"] == 1000  # type: ignore[index]

  def test_a_non_registered_company_books_a_learned_25_template_gross(self) -> None:
    template = make_categorization_template(debit_account="6200", credit_account="1930", vat_treatment="standard_25")
    match = _match(template, 0.85)
    tx = make_transaction(amount=-1250)
    registered = build_mapping_result_from_counterparty_template(match, tx, "enskild_firma", True)
    assert registered == build_mapping_result_from_counterparty_template(match, tx, "enskild_firma")
    assert len(registered["vat_lines"]) == 1
    not_registered = build_mapping_result_from_counterparty_template(match, tx, "enskild_firma", False)
    assert not_registered["debit_account"] == "6200"
    assert not_registered["vat_lines"] == []

  def test_a_non_registered_company_keeps_a_learned_reverse_charge_pair(self) -> None:
    template = make_categorization_template(debit_account="6540", credit_account="1930", vat_treatment="reverse_charge")
    match = _match(template, 0.8)
    tx = make_transaction(amount=-5000)
    assert (
      build_mapping_result_from_counterparty_template(match, tx, "aktiebolag", False)["vat_lines"]
      == build_mapping_result_from_counterparty_template(match, tx, "aktiebolag")["vat_lines"]
    )

  def test_a_non_registered_company_drops_the_vat_line_of_a_learned_multi_line_pattern(self) -> None:
    template = make_categorization_template(
      debit_account="6200",
      credit_account="1930",
      vat_treatment="standard_25",
      line_pattern=[
        {"type": "business", "account": "6200", "side": "debit", "ratio": 1},
        {"type": "vat", "account": "2641", "side": "debit", "vat_rate": 0.25},
      ],
    )
    match = _match(template, 0.9)
    tx = make_transaction(amount=-1250)
    registered = build_mapping_result_from_counterparty_template(match, tx, "enskild_firma", True)
    assert registered["all_lines_complete"] is True
    assert [(line["account_number"], line["debit_amount"]) for line in registered["vat_lines"]] == [("2641", 250), ("6200", 1000)]
    not_registered = build_mapping_result_from_counterparty_template(match, tx, "enskild_firma", False)
    assert not_registered["all_lines_complete"] is True
    assert [(line["account_number"], line["debit_amount"]) for line in not_registered["vat_lines"]] == [("6200", 1250)]

  @COUNTERPARTY_HEAD
  def test_books_utgaende_moms_for_an_income_transaction_on_a_pair_learned_from_sales(self) -> None:
    template = make_categorization_template(debit_account="1930", credit_account="3001", vat_treatment="standard_25", vat_account="2611")
    result = build_mapping_result_from_counterparty_template(_match(template, 0.8), make_transaction(amount=10000), "enskild_firma")
    assert _triples(result) == [("2611", 0, 2000)]

  def test_detects_private_accounts(self) -> None:
    template = make_categorization_template(debit_account="2013", credit_account="1930")
    result = build_mapping_result_from_counterparty_template(_match(template, 0.8), make_transaction(amount=-500), "enskild_firma")
    assert result["default_private"] is True


# ── Upsert ─────────────────────────────────────────────────

MAPPING_RESULT: dict[str, Any] = {
  "rule": None,
  "debit_account": "5410",
  "credit_account": "1930",
  "risk_level": "NONE",
  "confidence": 0.9,
  "requires_review": False,
  "default_private": False,
  "vat_lines": [],
  "description": "Test",
}


@pytest.mark.asyncio
class TestUpsertCounterpartyTemplate:
  async def test_inserts_new_template_for_unknown_counterparty(self, session: AsyncSession, company: Seeded) -> None:
    tx = make_transaction(merchant_name="New Company AB", date="2024-06-15")
    await upsert_counterparty_template(session, company.company_id, tx, MAPPING_RESULT, "user_approved")
    [row] = await template_rows(session, company.company_id)
    assert row["counterparty_name"] == "new company"
    assert row["debit_account"] == "5410"
    assert row["last_seen_date"] == "2024-06-15"

  async def test_learns_the_key_from_the_immutable_bank_original(self, session: AsyncSession, company: Seeded) -> None:
    tx = make_transaction(merchant_name=None, description="SPOTIFY AB", original_description="SPOTIFY AB Kortköp", date="2024-06-15")
    await upsert_counterparty_template(session, company.company_id, tx, MAPPING_RESULT, "auto_learned")
    rows = await template_rows(session, company.company_id)
    assert len(rows) == 1
    assert rows[0]["counterparty_name"] == normalize_counterparty_name("SPOTIFY AB Kortköp")
    assert rows[0]["counterparty_aliases"] == ["spotify ab kortköp"]

  async def test_does_not_throw_on_insert_error(self, session: AsyncSession, company: Seeded) -> None:
    await refuse_template_writes(session, "constraint violation")
    # Should not raise
    await upsert_counterparty_template(session, company.company_id, make_transaction(merchant_name="New Company AB"), MAPPING_RESULT, "user_approved")

  async def test_updates_existing_template_on_re_approval(self, session: AsyncSession, company: Seeded) -> None:
    existing = await insert_template(
      session,
      company.company_id,
      counterparty_name="ica maxi",
      debit_account="5410",
      credit_account="1930",
      occurrence_count=3,
      counterparty_aliases=["ica maxi"],
    )
    tx = make_transaction(merchant_name="ICA Maxi", date="2024-07-01")
    await upsert_counterparty_template(session, company.company_id, tx, MAPPING_RESULT, "user_approved")
    row = await template_row(session, existing["id"])
    assert row["occurrence_count"] == 4
    assert row["last_seen_date"] == "2024-07-01"

  async def test_resets_occurrence_count_on_correction(self, session: AsyncSession, company: Seeded) -> None:
    existing = await insert_template(
      session,
      company.company_id,
      counterparty_name="telia sverige",
      debit_account="6200",
      credit_account="1930",
      occurrence_count=10,
      confidence=Decimal("0.85"),
    )
    tx = make_transaction(merchant_name="Telia Sverige AB", date="2024-07-01")
    await upsert_counterparty_template(session, company.company_id, tx, MAPPING_RESULT, "user_approved")
    row = await template_row(session, existing["id"])
    assert row["debit_account"] == "5410"
    assert row["occurrence_count"] == 1
    assert row["confidence"] == 0.45
    assert row["corrections"] == 1

  async def test_skips_upsert_for_transactions_without_merchant_name(self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_write(*args: Any, **kwargs: Any) -> bool:
      raise AssertionError("no template read or write expected")

    monkeypatch.setattr(ct, "insert_or_update_template", no_write)
    tx = make_transaction(merchant_name=None, description="", original_description=None)
    await upsert_counterparty_template(session, company.company_id, tx, MAPPING_RESULT, "user_approved")
    assert await template_rows(session, company.company_id) == []

  async def test_learns_nothing_from_a_line_that_names_no_counterparty(self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_write(*args: Any, **kwargs: Any) -> bool:
      raise AssertionError("no template read or write expected")

    monkeypatch.setattr(ct, "insert_or_update_template", no_write)
    await upsert_counterparty_template(session, company.company_id, _bank_line("INTERNET BET 4"), MAPPING_RESULT, "user_approved")
    assert await template_rows(session, company.company_id) == []

  @COUNTERPARTY_HEAD
  async def test_learns_nothing_from_a_row_the_bank_sent_no_text_for(
    self, session: AsyncSession, company: Seeded, reads: list[tuple[str, dict[str, Any]]]
  ) -> None:
    # An own-account transfer, the booking that taught every later row without text (the feed stored FALLBACK_DESCRIPTION).
    transfer = {**MAPPING_RESULT, "debit_account": "1930", "credit_account": "1931"}
    await upsert_counterparty_template(session, company.company_id, _bank_line(FALLBACK_DESCRIPTION), transfer, "user_approved")
    # The TS's supabase.from was never called: no statement touched the template table.
    assert reads == []
    assert await template_rows(session, company.company_id) == []

  async def test_still_learns_a_row_whose_text_names_its_counterparty(self, session: AsyncSession, company: Seeded) -> None:
    await upsert_counterparty_template(session, company.company_id, _bank_line("Telia Sverige AB"), MAPPING_RESULT, "user_approved")
    assert len(await template_rows(session, company.company_id)) == 1


@pytest.fixture
def reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
  """Every statement the learner runs against categorization_templates (the TS's mocks recorded each from() call and
  its filters): SQL text and parameters."""
  calls: list[tuple[str, dict[str, Any]]] = []
  original = session.execute

  async def recording(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
    sql = str(statement)
    if "categorization_templates" in sql:
      calls.append((sql, dict(params) if isinstance(params, dict) else {}))
    return await original(statement, params, *args, **kwargs)

  monkeypatch.setattr(session, "execute", recording)
  return calls


_BY_ID = re.compile(r"\bid\s*=")


def _reads_by_id(reads: list[tuple[str, dict[str, Any]]]) -> bool:
  """A read filtered on a template id (the TS's filters.id)."""
  return any(_BY_ID.search(sql) for sql, _ in reads)


def _reads_with(reads: list[tuple[str, dict[str, Any]]], value: str) -> bool:
  """A statement that carries `value` among its parameters."""
  return any(value in {str(v) for v in params.values()} for _, params in reads)


async def _hosting(session: AsyncSession, company_id: Any, **overrides: Any) -> dict[str, Any]:
  return await insert_template(
    session,
    company_id,
    counterparty_name="levfakt nordisk hosting",
    counterparty_aliases=["levfakt nordisk hosting (1467)"],
    debit_account="5410",
    credit_account="1930",
    occurrence_count=5,
    confidence=calculate_confidence(5),
    source="sie_import",
    **overrides,
  )


def _abbreviated() -> dict[str, Any]:
  return make_transaction(merchant_name=None, description="NH HOSTING", original_description="NH HOSTING", date="2026-09-22")


async def _upsert_booked_on(session: AsyncSession, company_id: Any, mapping_result: dict[str, Any], template_id: str) -> None:
  """upsertCounterpartyTemplate(..., { bookedOnTemplateId }): the option exists only at f55bc8614."""
  upsert: Any = upsert_counterparty_template
  await upsert(session, company_id, _abbreviated(), mapping_result, "user_approved", booked_on_template_id=template_id)


@pytest.mark.asyncio
class TestARowBookedOnACounterpartTemplate:
  # accounted#36: the bank abbreviates the party, so its text shares no first name word with the template's key and the
  # token tier cannot match it. A booking on the template is what ties the two.

  @COUNTERPARTY_HEAD
  async def test_adds_the_rows_key_to_the_templates_aliases_and_counts_the_booking_there(self, session: AsyncSession, company: Seeded) -> None:
    hosting = await _hosting(session, company.company_id)
    await _upsert_booked_on(session, company.company_id, MAPPING_RESULT, hosting["id"])

    [row] = await template_rows(session, company.company_id)
    assert row["id"] == hosting["id"]
    assert row["occurrence_count"] == 6
    assert row["confidence"] == float(calculate_confidence(6))
    assert row["source"] == "user_approved"
    assert row["counterparty_aliases"] == ["levfakt nordisk hosting (1467)", "nh hosting"]
    # A re-approval: the template's accounts are not rewritten.
    assert (row["debit_account"], row["corrections"]) == ("5410", 0)

  @COUNTERPARTY_HEAD
  async def test_then_proposes_the_template_for_the_next_row_with_that_text_by_name(self, session: AsyncSession, company: Seeded) -> None:
    hosting = await _hosting(session, company.company_id)
    assert await find_counterparty_template(session, company.company_id, _abbreviated()) is None

    await _upsert_booked_on(session, company.company_id, MAPPING_RESULT, hosting["id"])

    nxt = make_transaction(merchant_name=None, description="NH HOSTING 4471", original_description="NH HOSTING 4471")
    match = await find_counterparty_template(session, company.company_id, nxt)
    assert match is not None
    assert match.template["id"] == hosting["id"]
    assert match.match_method == "exact_normalized"

  @COUNTERPARTY_HEAD
  async def test_accepts_the_rows_own_bank_ledger_as_the_same_pair(self, session: AsyncSession, company: Seeded) -> None:
    hosting = await _hosting(session, company.company_id)
    await _upsert_booked_on(session, company.company_id, {**MAPPING_RESULT, "credit_account": "1931"}, hosting["id"])

    [row] = await template_rows(session, company.company_id)
    assert row["id"] == hosting["id"]
    assert row["occurrence_count"] == 6

  @COUNTERPARTY_HEAD
  async def test_booked_otherwise_learns_under_the_rows_own_key_and_leaves_the_template_alone(self, session: AsyncSession, company: Seeded) -> None:
    hosting = await _hosting(session, company.company_id)
    await _upsert_booked_on(session, company.company_id, {**MAPPING_RESULT, "debit_account": "6540"}, hosting["id"])

    assert await template_row(session, hosting["id"]) == hosting
    [learned] = [r for r in await template_rows(session, company.company_id) if r["id"] != hosting["id"]]
    assert (learned["counterparty_name"], learned["counterparty_aliases"], learned["debit_account"]) == ("nh hosting", ["nh hosting"], "6540")

  @COUNTERPARTY_HEAD
  async def test_a_key_another_template_already_holds_stays_with_that_template(
    self, session: AsyncSession, company: Seeded, reads: list[tuple[str, dict[str, Any]]]
  ) -> None:
    hosting = await _hosting(session, company.company_id)
    owner = await insert_template(
      session,
      company.company_id,
      counterparty_name="nh hosting",
      counterparty_aliases=["nh hosting"],
      debit_account="5410",
      credit_account="1930",
      occurrence_count=2,
    )
    reads.clear()
    await _upsert_booked_on(session, company.company_id, MAPPING_RESULT, hosting["id"])
    assert not _reads_with(reads, hosting["id"])

    assert len(await template_rows(session, company.company_id)) == 2
    assert await template_row(session, hosting["id"]) == hosting
    assert (await template_row(session, owner["id"]))["occurrence_count"] == 3

  @COUNTERPARTY_HEAD
  async def test_a_template_that_is_gone_or_inactive_teaches_nothing_the_row_learns_under_its_own_key(self, session: AsyncSession, company: Seeded) -> None:
    hosting = await _hosting(session, company.company_id, is_active=False)
    await _upsert_booked_on(session, company.company_id, MAPPING_RESULT, hosting["id"])

    assert await template_row(session, hosting["id"]) == hosting
    [learned] = [r for r in await template_rows(session, company.company_id) if r["id"] != hosting["id"]]
    assert learned["counterparty_name"] == "nh hosting"

  async def test_without_a_template_named_by_the_booking_nothing_changes_a_new_template_under_the_rows_key(
    self, session: AsyncSession, company: Seeded, reads: list[tuple[str, dict[str, Any]]]
  ) -> None:
    hosting = await _hosting(session, company.company_id)
    reads.clear()
    await upsert_counterparty_template(session, company.company_id, _abbreviated(), MAPPING_RESULT, "user_approved")
    assert not _reads_by_id(reads)

    assert await template_row(session, hosting["id"]) == hosting
    [learned] = [r for r in await template_rows(session, company.company_id) if r["id"] != hosting["id"]]
    assert learned["counterparty_name"] == "nh hosting"


# ── Source Priority ──────────────────────────────────────────


class TestResolveSource:
  def test_sie_import_does_not_downgrade_user_approved(self) -> None:
    assert resolve_source("user_approved", "sie_import") == "user_approved"

  def test_user_approved_upgrades_auto_learned(self) -> None:
    assert resolve_source("auto_learned", "user_approved") == "user_approved"

  def test_sie_import_upgrades_auto_learned(self) -> None:
    assert resolve_source("auto_learned", "sie_import") == "sie_import"

  def test_auto_learned_does_not_upgrade_sie_import(self) -> None:
    assert resolve_source("sie_import", "auto_learned") == "sie_import"

  def test_same_source_returns_same_source(self) -> None:
    assert resolve_source("user_approved", "user_approved") == "user_approved"
    assert resolve_source("sie_import", "sie_import") == "sie_import"


# ── insertOrUpdateTemplate ───────────────────────────────────


def _params(**overrides: Any) -> TemplateUpsertParams:
  values: dict[str, Any] = {
    "counterparty_name": "telia",
    "aliases": ["telia sverige ab"],
    "debit_account": "6200",
    "credit_account": "1930",
    "vat_treatment": "standard_25",
    "vat_account": "2641",
    "category": None,
    "occurrence_count": 1,
    "confidence": 0.45,
    "last_seen_date": "2024-06-15",
    "source": "sie_import",
    **overrides,
  }
  return TemplateUpsertParams(**values)


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The template reads insert_or_update_template makes (the TS counted supabase.from calls)."""
  calls: list[str] = []
  original = ct._select_one

  async def recording(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
    calls.append("alias" if "counterparty_aliases @>" in sql else "name")
    return await original(session, sql, params)

  monkeypatch.setattr(ct, "_select_one", recording)
  return calls


@pytest.mark.asyncio
class TestInsertOrUpdateTemplate:
  async def test_inserts_new_template_when_existing_template_is_none(self, session: AsyncSession, company: Seeded, lookups: list[str]) -> None:
    assert await insert_or_update_template(session, company.company_id, _params(), None) is True
    assert lookups == []
    [row] = await template_rows(session, company.company_id)
    assert row["counterparty_name"] == "telia"
    assert row["source"] == "sie_import"

  async def test_uses_pre_fetched_template_without_db_lookup(self, session: AsyncSession, company: Seeded, lookups: list[str]) -> None:
    existing = await insert_template(session, company.company_id, debit_account="6200", credit_account="1930", occurrence_count=5, source="auto_learned")
    await insert_or_update_template(session, company.company_id, _params(), existing)
    # No read before the update: only the update call.
    assert lookups == []
    assert (await template_row(session, existing["id"]))["occurrence_count"] == 6

  async def test_accumulates_occurrence_count_on_re_approval(self, session: AsyncSession, company: Seeded) -> None:
    existing = await insert_template(session, company.company_id, debit_account="6200", credit_account="1930", occurrence_count=5)
    await insert_or_update_template(session, company.company_id, _params(occurrence_count=10), existing)
    row = await template_row(session, existing["id"])
    assert row["occurrence_count"] == 15
    assert row["confidence"] == float(calculate_confidence(15))

  async def test_respects_source_priority(self, session: AsyncSession, company: Seeded) -> None:
    existing = await insert_template(session, company.company_id, debit_account="5410", credit_account="1930", source="user_approved")
    await insert_or_update_template(session, company.company_id, _params(), existing)
    row = await template_row(session, existing["id"])
    assert row["debit_account"] == "6200"  # the correction is applied ...
    assert row["source"] == "user_approved"  # ... without downgrading the source to sie_import

  async def test_does_db_lookup_by_name_then_by_alias_when_existing_template_is_omitted(
    self, session: AsyncSession, company: Seeded, lookups: list[str]
  ) -> None:
    await insert_or_update_template(session, company.company_id, _params())
    # Three calls: select by name + select by alias + insert
    assert lookups == ["name", "alias"]
    assert len(await template_rows(session, company.company_id)) == 1

  async def test_re_approval_lands_on_a_renamed_template_through_its_alias(self, session: AsyncSession, company: Seeded, lookups: list[str]) -> None:
    renamed = await insert_template(
      session,
      company.company_id,
      counterparty_name="spotify",
      counterparty_aliases=["spotify ab stockholm 4471 kortköp", "spotify ab stockholm 4471"],
      debit_account="6200",
      credit_account="1930",
      occurrence_count=5,
    )
    await insert_or_update_template(session, company.company_id, _params(counterparty_name="spotify ab stockholm 4471"))
    assert lookups == ["name", "alias"]
    rows = await template_rows(session, company.company_id)
    assert [r["id"] for r in rows] == [renamed["id"]]  # no insert
    assert rows[0]["occurrence_count"] == 6

  @COUNTERPARTY_HEAD
  async def test_counts_the_approval_on_the_row_a_parallel_booking_inserted_first(
    self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The parallel booking's row is committed between this booking's two lookups and its insert, which loses the race on
    # the (company_id, counterparty_name) key (23505).
    raced = await insert_template(
      session, company.company_id, counterparty_name="telia", debit_account="6200", credit_account="1930", occurrence_count=1, source="user_approved"
    )
    original = ct._select_one
    misses = [None, None]

    async def racing(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
      if misses:
        return misses.pop()
      return await original(session, sql, params)

    monkeypatch.setattr(ct, "_select_one", racing)
    # The TS counted the insert calls: a sequence bumped by a BEFORE INSERT trigger counts the attempts, the one that
    # lost the race included (nextval survives the rollback of its savepoint).
    await session.execute(text("CREATE SEQUENCE pg_temp.template_insert_attempts"))
    await session.execute(
      text(
        "CREATE FUNCTION pg_temp.count_template_insert() RETURNS trigger LANGUAGE plpgsql AS "
        + "$$ BEGIN PERFORM nextval('pg_temp.template_insert_attempts'); RETURN NEW; END $$"
      )
    )
    await session.execute(
      text("CREATE TRIGGER count_template_insert BEFORE INSERT ON categorization_templates FOR EACH ROW EXECUTE FUNCTION pg_temp.count_template_insert()")
    )

    written = await insert_or_update_template(session, company.company_id, _params(source="user_approved"))

    attempts = await session.scalar(text("SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM pg_temp.template_insert_attempts"))
    assert attempts == 1
    assert written is True
    rows = await template_rows(session, company.company_id)
    assert [r["id"] for r in rows] == [raced["id"]]
    assert rows[0]["occurrence_count"] == 2

  # crm#1046: which of the company's cash ledgers the money settled on is a fact of the transaction
  # (applySettlementAccount books the bank leg on the transaction's own ledger), not something the template learns.
  @COUNTERPARTY_HEAD
  async def test_treats_the_same_fee_booked_from_another_own_cash_account_as_a_re_approval_not_a_correction(
    self, session: AsyncSession, company: Seeded
  ) -> None:
    learned_on_gbp = await insert_template(session, company.company_id, debit_account="6570", credit_account="1934", occurrence_count=6, corrections=0)
    await insert_or_update_template(
      session, company.company_id, _params(debit_account="6570", credit_account="1932", occurrence_count=1, source="user_approved"), learned_on_gbp
    )
    row = await template_row(session, learned_on_gbp["id"])
    assert row["occurrence_count"] == 7
    assert row["corrections"] == 0
    assert row["credit_account"] == "1934"

  @COUNTERPARTY_HEAD
  async def test_treats_an_income_booked_into_another_own_cash_account_as_a_re_approval(self, session: AsyncSession, company: Seeded) -> None:
    learned = await insert_template(session, company.company_id, debit_account="1934", credit_account="3044", occurrence_count=2)
    await insert_or_update_template(session, company.company_id, _params(debit_account="1932", credit_account="3044", occurrence_count=1), learned)
    row = await template_row(session, learned["id"])
    assert row["occurrence_count"] == 3
    assert row["debit_account"] == "1934"

  async def test_still_counts_a_changed_business_account_as_a_correction(self, session: AsyncSession, company: Seeded) -> None:
    learned = await insert_template(session, company.company_id, debit_account="6570", credit_account="1934", occurrence_count=6, corrections=0)
    await insert_or_update_template(session, company.company_id, _params(debit_account="6991", credit_account="1932", occurrence_count=1), learned)
    row = await template_row(session, learned["id"])
    assert row["debit_account"] == "6991"
    assert row["corrections"] == 1

  async def test_still_counts_a_changed_money_leg_that_is_not_a_cash_ledger_as_a_correction(self, session: AsyncSession, company: Seeded) -> None:
    learned = await insert_template(session, company.company_id, debit_account="6570", credit_account="2440", occurrence_count=6, corrections=0)
    await insert_or_update_template(session, company.company_id, _params(debit_account="6570", credit_account="1932", occurrence_count=1), learned)
    row = await template_row(session, learned["id"])
    assert row["credit_account"] == "1932"
    assert row["corrections"] == 1

  async def test_compares_an_own_account_transfer_pair_as_stored_another_counter_account_is_a_correction(self, session: AsyncSession, company: Seeded) -> None:
    learned = await insert_template(session, company.company_id, debit_account="1934", credit_account="1932", occurrence_count=3, corrections=0)
    await insert_or_update_template(
      session,
      company.company_id,
      _params(debit_account="1935", credit_account="1932", occurrence_count=1, vat_treatment=None, vat_account=None),
      learned,
    )
    row = await template_row(session, learned["id"])
    assert row["debit_account"] == "1935"
    assert row["corrections"] == 1


@pytest.mark.asyncio
class TestFindAfterARename:
  async def test_still_proposes_a_template_renamed_to_a_label_for_a_new_bank_line_variant(self, session: AsyncSession, company: Seeded) -> None:
    renamed = await insert_template(
      session,
      company.company_id,
      counterparty_name="musik",
      counterparty_aliases=["kortköp 260612 spotify ab", "spotify"],
      occurrence_count=2,
      confidence=Decimal("0.6"),
    )
    match = await find_counterparty_template(session, company.company_id, _bank_line("Kortköp 260705 SPOTIFY AB"))
    assert match is not None
    assert match.template["id"] == renamed["id"]
    assert match.match_method == "exact_normalized"

  async def test_a_real_counterparty_name_beats_another_template_carrying_the_same_string_as_alias(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_name="musik", counterparty_aliases=["spotify"], occurrence_count=9)
    owner = await insert_template(session, company.company_id, counterparty_name="spotify", counterparty_aliases=[], occurrence_count=4)
    match = await find_counterparty_template(session, company.company_id, _bank_line("Kortköp 260705 SPOTIFY AB"))
    assert match is not None
    assert match.template["id"] == owner["id"]

  async def test_a_bank_line_that_is_exactly_a_canonical_name_resolves_to_its_owner(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, counterparty_name="musik", counterparty_aliases=["spotify"], occurrence_count=9)
    owner = await insert_template(session, company.company_id, counterparty_name="spotify", counterparty_aliases=[], occurrence_count=4)
    tx = make_transaction(merchant_name="spotify", original_description="spotify", description="spotify")
    match = await find_counterparty_template(session, company.company_id, tx)
    assert match is not None
    assert match.template["id"] == owner["id"]


# ── populateTemplatesFromSieVouchers ─────────────────────────


def _two_line(description: str, number: int, business: str, amount: int, settlement: str = "1930", **overrides: Any) -> dict[str, Any]:
  return make_sie_voucher(
    description=description, number=number, lines=[{"account": settlement, "amount": -amount}, {"account": business, "amount": amount}], **overrides
  )


@pytest.mark.asyncio
class TestPopulateTemplatesFromSieVouchers:
  async def test_returns_0_for_empty_vouchers(self, session: AsyncSession, company: Seeded) -> None:
    assert await populate_templates_from_sie_vouchers(session, company.company_id, []) == 0

  async def test_groups_vouchers_by_normalized_description(self, session: AsyncSession, company: Seeded) -> None:
    vouchers = [
      make_sie_voucher(description="Telia Sverige AB", number=1),
      make_sie_voucher(description="TELIA SVERIGE", number=2),
      make_sie_voucher(description="telia sverige ab", number=3),
    ]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 1
    [row] = await template_rows(session, company.company_id)
    assert row["counterparty_name"] == "telia sverige"

  async def test_skips_groups_with_fewer_than_2_occurrences(self, session: AsyncSession, company: Seeded) -> None:
    assert await populate_templates_from_sie_vouchers(session, company.company_id, [make_sie_voucher(description="Telia", number=1)]) == 0

  async def test_accepts_groups_with_sufficient_dominance(self, session: AsyncSession, company: Seeded) -> None:
    vouchers = [_two_line("Telia", n, "6212", 1000) for n in (1, 2, 3)] + [_two_line("Telia", 4, "6230", 1000)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 1

  async def test_rejects_groups_with_insufficient_dominance(self, session: AsyncSession, company: Seeded) -> None:
    vouchers = [
      _two_line("Telia", 1, "6212", 1000),
      _two_line("Telia", 2, "6212", 1000),
      _two_line("Telia", 3, "6230", 1000),
      _two_line("Telia", 4, "6230", 1000),
    ]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 0

  async def test_skips_descriptions_in_skip_set(self, session: AsyncSession, company: Seeded) -> None:
    vouchers = [make_sie_voucher(description="Lön", number=n) for n in (1, 2, 3)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 0

  async def test_skips_split_bookings_with_more_than_5_business_accounts(self, session: AsyncSession, company: Seeded) -> None:
    lines = [{"account": "1930", "amount": -6000}] + [{"account": a, "amount": 1000} for a in ("6200", "6210", "6220", "6230", "6240", "6250")]
    vouchers = [make_sie_voucher(description="Complex booking", number=i + 1, lines=lines) for i in range(3)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 0

  async def test_extracts_vat_treatment_from_2641_line(self, session: AsyncSession, company: Seeded) -> None:
    lines = [{"account": "1930", "amount": -1250}, {"account": "6100", "amount": 1000}, {"account": "2641", "amount": 250}]
    vouchers = [make_sie_voucher(description="Kontorsmaterial AB", number=i + 1, lines=lines) for i in range(3)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 1
    [row] = await template_rows(session, company.company_id)
    assert (row["vat_treatment"], row["vat_account"]) == ("standard_25", "2641")

  async def test_filters_out_old_vouchers_beyond_recency_window(self, session: AsyncSession, company: Seeded) -> None:
    recent, old = date(2024, 6, 15), date(2021, 1, 1)  # old is >24 months before recent
    vouchers = [make_sie_voucher(description="Old Company", date=old, number=n) for n in (1, 2, 3)] + [
      make_sie_voucher(description="Recent Company", date=recent, number=4)
    ]
    # Only 1 recent voucher for "Recent Company": below min count, 0 templates
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 0

  async def test_computes_sie_confidence_formula_correctly(self, session: AsyncSession, company: Seeded) -> None:
    vouchers = [_two_line("Telia", i + 1, "6212", 1000) for i in range(38)] + [_two_line("Telia", 39 + i, "6230", 1000) for i in range(2)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 1
    # dominance = 38/40 = 0.95, confidence = 0.95 * (1 - 1/38) ≈ 0.925 (the stored figure is pinned against Node by
    # tests/bookkeeping/test_counterparty_populate_parity.py, 0.93 as Node computes it)

  async def test_recognizes_1510_receivables_as_settlement_account(self, session: AsyncSession, company: Seeded) -> None:
    lines = [{"account": "1510", "amount": 10000}, {"account": "3001", "amount": -10000}]
    vouchers = [make_sie_voucher(description="Kund AB", number=i + 1, lines=lines) for i in range(3)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 1

  async def test_recognizes_2890_credit_card_as_settlement_account(self, session: AsyncSession, company: Seeded) -> None:
    vouchers = [_two_line("Företaget AB", i + 1, "6200", 1000, settlement="2890") for i in range(3)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 1

  async def test_end_to_end_multiple_counterparties_filters_correctly(self, session: AsyncSession, company: Seeded) -> None:
    vouchers = (
      [_two_line("Telia", i + 1, "6212", 500) for i in range(5)]
      + [_two_line("ICA Maxi", 10 + i, "4010", 200) for i in range(4)]
      + [_two_line("Rare Supplier", 20, "6590", 100)]
    )
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 2
    assert sorted(r["counterparty_name"] for r in await template_rows(session, company.company_id)) == ["ica maxi", "telia"]


# ── dimensions propagation (PR7) ─────────────────────────────


class TestDimensionsPropagationMultiLine:
  def test_materialized_business_lines_carry_the_pattern_bag(self) -> None:
    template = make_categorization_template(
      debit_account="5410",
      credit_account="1930",
      line_pattern=[
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
        {"account": "5410", "type": "business", "side": "debit", "ratio": 0.8, "dimensions": {"1": "KS01"}},
        # Even a (bogus) bag on a tax entry must not materialize: only business lines are tagged.
        {"account": "2710", "type": "tax", "side": "debit", "ratio": 0.2, "dimensions": {"1": "KS01"}},
      ],
    )
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), make_transaction(amount=-1250), "enskild_firma")
    assert result["all_lines_complete"] is True
    assert _find(result, "5410")["dimensions"] == {"1": "KS01"}
    assert "dimensions" not in _find(result, "2641")
    assert "dimensions" not in _find(result, "2710")

  def test_a_pattern_business_line_without_a_bag_materializes_untagged(self) -> None:
    template = make_categorization_template(
      debit_account="5410", credit_account="1930", line_pattern=[{"account": "5410", "type": "business", "side": "debit", "ratio": 1}]
    )
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), make_transaction(amount=-1000), "enskild_firma")
    assert "dimensions" not in _find(result, "5410")

  def test_marks_the_business_lines_and_only_them(self) -> None:
    template = make_categorization_template(
      debit_account="5410",
      credit_account="1930",
      line_pattern=[
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
        {"account": "5410", "type": "business", "side": "debit", "ratio": 0.3334},
        {"account": "6110", "type": "business", "side": "debit", "ratio": 0.3334},
        {"account": "2710", "type": "tax", "side": "debit", "ratio": 0.3334},
      ],
    )
    # Three 0.3334 ratios over-allocate, so a 3740 rounding line appears.
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), make_transaction(amount=-125), "enskild_firma")
    assert sorted(line["account_number"] for line in result["vat_lines"] if line.get("business_line")) == ["5410", "6110"]
    assert any(line["account_number"] == "3740" for line in result["vat_lines"])

  def test_an_explicit_categorize_bag_reaches_the_booked_business_lines_per_key(self) -> None:
    template = make_categorization_template(
      debit_account="5410",
      credit_account="1930",
      line_pattern=[
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
        {"account": "5410", "type": "business", "side": "debit", "ratio": 1, "dimensions": {"1": "KS01", "6": "P001"}},
      ],
    )
    tx = make_transaction(amount=-1250)
    mapping = dict(build_mapping_result_from_counterparty_template(_match(template, 0.9), tx, "enskild_firma"))
    mapping["dimensions"] = {"6": "P002"}
    lines = build_transaction_entry_lines(tx, mapping)
    assert _line(lines, "5410")["dimensions"] == {"1": "KS01", "6": "P002"}  # type: ignore[index]
    assert "dimensions" not in _line(lines, "2641")  # type: ignore[operator]
    assert "dimensions" not in _line(lines, "1930")  # type: ignore[operator]


@pytest.mark.asyncio
class TestPopulateLinePatternDimensionLearning:
  async def _pattern(self, session: AsyncSession, company: Seeded) -> list[dict[str, Any]]:
    [row] = await template_rows(session, company.company_id)
    assert row["line_pattern"] is not None
    return row["line_pattern"]

  async def test_preserves_a_business_line_bag_only_when_every_voucher_occurrence_has_it(self, session: AsyncSession, company: Seeded) -> None:
    lines = [
      {"account": "1930", "amount": -1100},
      {"account": "6212", "amount": 600, "dimensions": {"1": "KS01"}},
      {"account": "5410", "amount": 500, "dimensions": {"6": "P001"}},
    ]
    vouchers = [make_sie_voucher(description="Projektbygget AB", number=i + 1, lines=lines) for i in range(3)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 1
    pattern = await self._pattern(session, company)
    assert next(e for e in pattern if e["account"] == "6212")["dimensions"] == {"1": "KS01"}
    assert next(e for e in pattern if e["account"] == "5410")["dimensions"] == {"6": "P001"}

  async def test_drops_the_bag_when_a_voucher_disagrees_or_leaves_the_line_untagged(self, session: AsyncSession, company: Seeded) -> None:
    def lines_for(v: int) -> list[dict[str, Any]]:
      return [
        {"account": "1930", "amount": -1100},
        {"account": "6212", "amount": 600, "dimensions": {"1": "KS02"} if v == 2 else {"1": "KS01"}},
        {"account": "5410", "amount": 500} if v == 2 else {"account": "5410", "amount": 500, "dimensions": {"6": "P001"}},
      ]

    vouchers = [make_sie_voucher(description="Projektbygget AB", number=v, lines=lines_for(v)) for v in (1, 2, 3)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 1
    pattern = await self._pattern(session, company)
    assert "dimensions" not in next(e for e in pattern if e["account"] == "6212")
    assert "dimensions" not in next(e for e in pattern if e["account"] == "5410")


# ── line-pattern rounding diff on 3740 (issue #1898) ─────────


def _expense_triple(ratio: float) -> list[dict[str, Any]]:
  return [{"account": a, "type": "business", "side": "debit", "ratio": ratio} for a in ("6110", "6212", "6991")]


class TestLinePatternRoundingDiff:
  def test_books_an_over_allocating_pattern_rounding_diff_on_3740_opposite_the_business_side(self) -> None:
    template = make_categorization_template(debit_account="6110", credit_account="1930", line_pattern=_expense_triple(0.3334))
    tx = make_transaction(amount=-100)
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), tx, "enskild_firma")
    # 3 x 33.34 = 100.02 over-allocates by 0.02: 3740 offsets on the credit side
    for account in ("6110", "6212", "6991"):
      assert _find(result, account)["debit_amount"] == Decimal("33.34")
    rounding = _find(result, "3740")
    assert rounding["credit_amount"] == Decimal("0.02")
    assert rounding["debit_amount"] == 0
    assert _sums(tx, result) == (Decimal("100.02"), Decimal("100.02"))

  def test_balances_a_normalized_50_50_pattern_on_an_odd_ore_amount(self) -> None:
    template = make_categorization_template(
      debit_account="6110",
      credit_account="1930",
      line_pattern=[
        {"account": "6110", "type": "business", "side": "debit", "ratio": 0.5},
        {"account": "6212", "type": "business", "side": "debit", "ratio": 0.5},
      ],
    )
    tx = make_transaction(amount=-100.03)
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), tx, "enskild_firma")
    # 50.015 rounds to 50.02 twice: ratios that sum to exactly 1 still over-allocate
    assert _find(result, "6110")["debit_amount"] == Decimal("50.02")
    assert _find(result, "6212")["debit_amount"] == Decimal("50.02")
    rounding = _find(result, "3740")
    assert rounding["credit_amount"] == Decimal("0.01")
    assert rounding["debit_amount"] == 0
    debit_sum, credit_sum = _sums(tx, result)
    assert debit_sum == credit_sum

  def test_keeps_an_under_allocating_diff_on_the_business_side(self) -> None:
    template = make_categorization_template(debit_account="6110", credit_account="1930", line_pattern=_expense_triple(0.333))
    tx = make_transaction(amount=-100)
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), tx, "enskild_firma")
    # 3 x 33.30 = 99.90 under-allocates by 0.10: business-side placement
    rounding = _find(result, "3740")
    assert rounding["debit_amount"] == Decimal("0.1")
    assert rounding["credit_amount"] == 0
    assert _sums(tx, result) == (100, 100)

  def test_mirrors_the_over_allocation_rounding_leg_on_sign_mismatch(self) -> None:
    template = make_categorization_template(debit_account="6110", credit_account="1930", line_pattern=_expense_triple(0.3334))
    tx = make_transaction(amount=100)  # refund of a three-way expense
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), tx, "enskild_firma")
    assert result["direction_mismatch"] is True
    for account in ("6110", "6212", "6991"):
      assert _find(result, account)["credit_amount"] == Decimal("33.34")
    # Mirrored business side is credit, so the over-allocation offset lands on debit
    rounding = _find(result, "3740")
    assert rounding["debit_amount"] == Decimal("0.02")
    assert rounding["credit_amount"] == 0
    assert _sums(tx, result) == (Decimal("100.02"), Decimal("100.02"))


# ── learning-loop repair (issue #865) ────────────────────────


class TestDirectionMismatchBuilders:
  def test_mirrors_an_expense_learned_template_for_an_incoming_refund(self) -> None:
    template = make_categorization_template(debit_account="6200", credit_account="1930", vat_treatment="standard_25")
    result = build_mapping_result_from_counterparty_template(_match(template, 0.85), make_transaction(amount=1250), "enskild_firma")
    # Mirrored: settle on debit (bank), reduce the expense on credit
    assert result["debit_account"] == "1930"
    assert result["credit_account"] == "6200"
    assert result["requires_review"] is True
    assert result["direction_mismatch"] is True
    # Input VAT mirrored: credit 2641 for the VAT share of 1250 = 250
    assert _triples(result) == [("2641", 0, 250)]

  def test_mirrors_both_fiktiv_moms_legs_for_a_reverse_charge_credit_note(self) -> None:
    template = make_categorization_template(
      counterparty_name="google cloud emea", debit_account="4535", credit_account="1930", vat_treatment="reverse_charge", vat_account="2645"
    )
    tx = make_transaction(amount=5000)  # credit note from an RC supplier
    result = build_mapping_result_from_counterparty_template(_match(template, 0.85), tx, "aktiebolag")
    assert result["direction_mismatch"] is True
    # The original purchase books debit 2645 / credit 2614; the mirror flips both
    assert _find(result, "2645")["credit_amount"] == 1250
    assert _find(result, "2614")["debit_amount"] == 1250
    # The RC pair nets to zero, the business keeps the gross amount, and the whole entry balances
    debit_sum, credit_sum = _sums(tx, result)
    assert debit_sum == credit_sum
    assert _line(build_transaction_entry_lines(tx, result), "4535")["credit_amount"] == 5000  # type: ignore[index]

  def test_mirrors_an_income_learned_template_for_an_outgoing_repayment_without_vat_lines(self) -> None:
    template = make_categorization_template(counterparty_name="kund ab", debit_account="1930", credit_account="3001", vat_treatment=None, vat_account=None)
    result = build_mapping_result_from_counterparty_template(_match(template, 0.8, "exact_normalized"), make_transaction(amount=-5000), "aktiebolag")
    assert result["debit_account"] == "3001"
    assert result["credit_account"] == "1930"
    assert result["requires_review"] is True
    assert result["direction_mismatch"] is True
    assert result["vat_lines"] == []

  def test_mirrors_every_side_of_a_multi_line_pattern_on_sign_mismatch(self) -> None:
    template = make_categorization_template(
      debit_account="5410",
      credit_account="1930",
      line_pattern=[
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
        {"account": "5410", "type": "business", "side": "debit", "ratio": 1},
      ],
    )
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), make_transaction(amount=1250), "enskild_firma")
    assert result["all_lines_complete"] is True
    assert result["requires_review"] is True
    assert result["direction_mismatch"] is True
    assert result["debit_account"] == "1930"
    assert result["credit_account"] == "5410"
    assert (_find(result, "2641")["credit_amount"], _find(result, "2641")["debit_amount"]) == (250, 0)
    assert (_find(result, "5410")["credit_amount"], _find(result, "5410")["debit_amount"]) == (1000, 0)


def _refund_params(**overrides: Any) -> TemplateUpsertParams:
  values: dict[str, Any] = {
    "counterparty_name": "telia",
    "aliases": [],
    "debit_account": "1930",
    "credit_account": "3001",
    "vat_treatment": None,
    "vat_account": None,
    "category": None,
    "occurrence_count": 1,
    "confidence": 0.45,
    "last_seen_date": "2024-07-01",
    "source": "user_approved",
    **overrides,
  }
  return TemplateUpsertParams(**values)


@pytest.mark.asyncio
class TestDirectionMismatchLearning:
  async def test_does_not_learn_from_a_direction_mismatched_booking(self, session: AsyncSession, company: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_write(*args: Any, **kwargs: Any) -> bool:
      raise AssertionError("no template read or write expected")

    monkeypatch.setattr(ct, "insert_or_update_template", no_write)
    mismatch = {
      "rule": None,
      "debit_account": "1930",
      "credit_account": "6200",
      "risk_level": "NONE",
      "confidence": 0.85,
      "requires_review": True,
      "direction_mismatch": True,
      "default_private": False,
      "vat_lines": [],
      "description": "Motpart: telia (retur/återbetalning)",
    }
    await upsert_counterparty_template(session, company.company_id, make_transaction(merchant_name="Telia Sverige AB", amount=1250), mismatch, "user_approved")
    assert await template_rows(session, company.company_id) == []

  async def test_refuses_an_opposite_direction_correction_of_an_existing_template(self, session: AsyncSession, company: Seeded) -> None:
    existing = await insert_template(session, company.company_id, debit_account="6200", credit_account="1930")
    params = _refund_params(aliases=["telia refund"], credit_account="3990")  # refund shape: settlement moved to debit
    assert await insert_or_update_template(session, company.company_id, params, existing) is False
    assert await template_row(session, existing["id"]) == existing

  async def test_falls_back_to_the_pattern_direction_when_the_legacy_fields_cannot_classify(self, session: AsyncSession, company: Seeded) -> None:
    # Both legacy fields settlement-ish -> legacy direction 'unknown'; the pattern's business sides say expense.
    existing = await insert_template(
      session,
      company.company_id,
      debit_account="2440",
      credit_account="1930",
      line_pattern=[
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
        {"account": "5410", "type": "business", "side": "debit", "ratio": 1},
      ],
    )
    assert await insert_or_update_template(session, company.company_id, _refund_params(), existing) is False
    assert await template_row(session, existing["id"]) == existing

  async def test_still_applies_a_same_direction_account_correction(self, session: AsyncSession, company: Seeded) -> None:
    existing = await insert_template(session, company.company_id, debit_account="6200", credit_account="1930")
    params = _refund_params(debit_account="6230", credit_account="1930", vat_treatment="standard_25", vat_account="2641")  # still expense-shaped
    assert await insert_or_update_template(session, company.company_id, params, existing) is True
    assert (await template_row(session, existing["id"]))["debit_account"] == "6230"


class TestReduced12Transition:
  def _stale(self) -> dict[str, Any]:
    # learned before the 12 -> 6 livsmedel change
    return make_categorization_template(debit_account="4010", credit_account="1930", vat_treatment="reduced_12", last_seen_date="2026-03-10")

  def test_review_gates_a_stale_12_template_applied_after_the_transition(self) -> None:
    result = build_mapping_result_from_counterparty_template(_match(self._stale(), 0.85), make_transaction(amount=-560, date="2026-05-02"), "enskild_firma")
    assert result["requires_review"] is True
    assert "direction_mismatch" not in result

  def test_does_not_gate_a_12_template_re_confirmed_after_the_transition(self) -> None:
    # e.g. restaurant/hotel: legitimately still 12%
    template = make_categorization_template(debit_account="5831", credit_account="1930", vat_treatment="reduced_12", last_seen_date="2026-04-20")
    result = build_mapping_result_from_counterparty_template(_match(template, 0.85), make_transaction(amount=-560, date="2026-05-02"), "enskild_firma")
    assert result["requires_review"] is False

  def test_does_not_gate_pre_transition_transaction_dates_or_other_rates(self) -> None:
    backdated = make_transaction(amount=-560, date="2026-03-20")
    assert build_mapping_result_from_counterparty_template(_match(self._stale(), 0.85), backdated, "enskild_firma")["requires_review"] is False
    t25 = make_categorization_template(vat_treatment="standard_25", last_seen_date="2026-03-10")
    tx = make_transaction(amount=-560, date="2026-05-02")
    assert build_mapping_result_from_counterparty_template(_match(t25, 0.85), tx, "enskild_firma")["requires_review"] is False

  def test_review_gates_a_stale_multi_line_pattern_carrying_a_12_vat_entry(self) -> None:
    template = make_categorization_template(
      debit_account="4010",
      credit_account="1930",
      vat_treatment=None,
      last_seen_date="2026-02-01",
      line_pattern=[
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.12},
        {"account": "4010", "type": "business", "side": "debit", "ratio": 1},
      ],
    )
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), make_transaction(amount=-1120, date="2026-05-02"), "enskild_firma")
    assert result["requires_review"] is True


class TestSekResolution:
  def test_computes_legacy_vat_lines_from_the_sek_amount(self) -> None:
    template = make_categorization_template(debit_account="6200", credit_account="1930", vat_treatment="standard_25")
    tx = make_transaction(amount=-100, currency="EUR", amount_sek=-1100, exchange_rate=11)
    result = build_mapping_result_from_counterparty_template(_match(template, 0.85), tx, "enskild_firma")
    # VAT share of 1100 SEK at 25% = 220, not 20 (which the EUR amount gives)
    assert result["vat_lines"][0]["debit_amount"] == 220

  def test_computes_multi_line_pattern_amounts_from_the_sek_amount_so_the_entry_balances(self) -> None:
    template = make_categorization_template(
      debit_account="5410",
      credit_account="1930",
      line_pattern=[
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
        {"account": "5410", "type": "business", "side": "debit", "ratio": 1},
      ],
    )
    tx = make_transaction(amount=-100, currency="EUR", amount_sek=-1100, exchange_rate=11)
    result = build_mapping_result_from_counterparty_template(_match(template, 0.9), tx, "enskild_firma")
    assert _find(result, "2641")["debit_amount"] == 220
    assert _find(result, "5410")["debit_amount"] == 880
    # Non-settlement lines sum to the SEK settlement amount: the entry balances
    assert sum(line["debit_amount"] for line in result["vat_lines"]) == 1100


@pytest.mark.asyncio
class TestSieVatRateInference:
  async def _row(self, session: AsyncSession, company: Seeded, description: str, lines: list[dict[str, Any]]) -> dict[str, Any]:
    vouchers = [make_sie_voucher(description=description, number=i + 1, lines=lines) for i in range(3)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 1
    [row] = await template_rows(session, company.company_id)
    return row

  async def test_learns_reduced_12_from_voucher_amounts_instead_of_hardcoding_25(self, session: AsyncSession, company: Seeded) -> None:
    lines = [{"account": "1930", "amount": -1120}, {"account": "6072", "amount": 1000}, {"account": "2641", "amount": 120}]  # 12% of the 1000 net
    row = await self._row(session, company, "Restaurang AB", lines)
    assert row["vat_treatment"] == "reduced_12"
    assert row["vat_account"] == "2641"

  @COUNTERPARTY_HEAD
  async def test_learns_the_moms_as_unknown_never_as_none_when_it_is_no_swedish_rate_of_the_net(self, session: AsyncSession, company: Seeded) -> None:
    lines = [{"account": "1930", "amount": -1190}, {"account": "6100", "amount": 1000}, {"account": "2641", "amount": 190}]  # 19%
    row = await self._row(session, company, "Utlandet Ltd", lines)
    assert row["vat_treatment"] == "unknown"
    assert row["vat_account"] == "2641"

  # #997: a replay regenerates the fiktiv moms (learnedReverseChargeLines, patternReverseChargeLines) instead of reading
  # it back, so a voucher whose moms it would book on other accounts must teach nothing. Learned, import VAT came back
  # as reverse charge (2614 ruta 30 and a 4535 basis in ruta 21 instead of 2615 ruta 60 and ruta 50), domestic reverse
  # charge's basis in ruta 21 instead of 24, and 12 % as 25 %.
  async def _learned_from_mix(self, session: AsyncSession, company: Seeded, groups: list[tuple[int, list[dict[str, Any]]]]) -> tuple[int, Any]:
    vouchers: list[dict[str, Any]] = []
    for count, lines in groups:
      vouchers.extend(make_sie_voucher(description="Leverantor AB", number=len(vouchers) + 1, lines=lines) for _ in range(count))
    count = await populate_templates_from_sie_vouchers(session, company.company_id, vouchers)
    rows = await template_rows(session, company.company_id)
    assert len(rows) == count
    return count, rows[0] if count > 0 else None

  async def _learned_from(self, session: AsyncSession, company: Seeded, lines: list[dict[str, Any]]) -> tuple[int, Any]:
    return await self._learned_from_mix(session, company, [(3, lines)])

  @pytest.mark.parametrize(
    "lines",
    [
      pytest.param([("1930", -1000), ("4010", 1000), ("2645", 250), ("2615", -250)], id="import VAT on an ordinary cost account (2645/2615)"),
      pytest.param([("1930", -1000), ("4545", 1000), ("2645", 250), ("2615", -250)], id="import VAT booked on the ruta 50 account 4545"),
      pytest.param(
        [("1930", -1000), ("4010", 1000), ("4545", 1000), ("4598", -1000), ("2645", 250), ("2615", -250)],
        id="import VAT beside a 4545/4598 basis pair, whose replay drops the moms",
      ),
      pytest.param([("1930", -1000), ("4010", 1000), ("2647", 250), ("2614", -250)], id="domestic reverse charge without a basis pair (2647/2614)"),
      pytest.param([("1930", -1000), ("4010", 1000), ("2645", 120), ("2624", -120)], id="12 % reverse charge on an account that does not carry the sats"),
      pytest.param(
        [("1930", -1250), ("4010", 1000), ("2641", 250), ("2645", 250), ("2614", -250)],
        id="reverse charge beside a deductible moms line, which the simple replay drops",
      ),
      pytest.param(
        [("1930", -1000), ("4010", 1000), ("4515", 500), ("4598", -500), ("4516", 500), ("4598", -500), ("2645", 185), ("2614", -125), ("2624", -60)],
        id="two basis pairs on one 4598, which averaging merges into another split of the sats",
      ),
      pytest.param([("1930", 1000), ("6540", -1000), ("2645", -250), ("2614", 250)], id="a reverse-charge credit note, replayed without moms"),
      pytest.param([("1930", -1000), ("4545", 1000), ("2645", 250), ("2614", -250)], id="reverse charge on the import account 4545"),
      pytest.param([("1930", -1000), ("6540", 1000), ("4535", 1000), ("4598", -1000)], id="a basis pair without fiktiv moms, whose replay adds 2645/2614"),
    ],
  )
  @COUNTERPARTY_HEAD
  async def test_teaches_nothing_from_a_voucher_whose_moms_the_replay_would_book_on_other_accounts(
    self, session: AsyncSession, company: Seeded, lines: list[tuple[str, int]]
  ) -> None:
    count, _ = await self._learned_from(session, company, _sie_lines(lines))
    assert count == 0

  async def test_learns_12_reverse_charge_on_the_eu_goods_12_basis_account_which_replays_at_its_own_sats(self, session: AsyncSession, company: Seeded) -> None:
    count, row = await self._learned_from(session, company, _sie_lines([("1930", -1000), ("4516", 1000), ("2645", 120), ("2624", -120)]))
    assert count == 1
    assert (row["debit_account"], row["vat_treatment"], row["line_pattern"]) == ("4516", "reverse_charge", None)

  @pytest.mark.needs_stub(RC_BASIS_RECONCILE)
  def test_a_reverse_charge_template_on_the_eu_goods_12_basis_account_replays_at_its_own_sats(self) -> None:
    # The replay half of the TS case above, split off because it goes through the booking door's reconcile.
    template = make_categorization_template(debit_account="4516", credit_account="1930", vat_treatment="reverse_charge", vat_account="2645")
    booked = _reconcile_rc_basis_with_cost_lines(
      build_mapping_result_from_counterparty_template(_match(template, 0.9), make_transaction(amount=-1000), "aktiebolag"), {}
    )
    assert _triples(booked) == [("2645", 120, 0), ("2624", 0, 120)]

  @COUNTERPARTY_HEAD
  async def test_still_learns_domestic_reverse_charge_with_its_4425_4598_basis_pair_which_replays_2647_2614(
    self, session: AsyncSession, company: Seeded
  ) -> None:
    count, row = await self._learned_from(
      session, company, _sie_lines([("1930", -1000), ("4010", 1000), ("4425", 1000), ("4598", -1000), ("2647", 250), ("2614", -250)])
    )
    assert count == 1
    learned = row["line_pattern"]
    assert sorted(e["account"] for e in learned) == ["4010", "4425", "4598"]
    assert _field(_field(ct.pattern_replay_plan(learned), "rcPair"), "kind") == "domestic_services"

  @COUNTERPARTY_HEAD
  def test_teaches_the_bank_link_door_nothing_from_an_import_verifikat_either(self) -> None:
    assert ct.verifikat_template_shape(_sie_lines([("1930", -1000), ("4010", 1000), ("2645", 250), ("2615", -250)])) is None
    shape = ct.verifikat_template_shape(_sie_lines([("1930", -1000), ("6540", 1000), ("2645", 250), ("2614", -250)]))
    assert (_field(shape, "vatTreatment"), _field(shape, "vatAccount")) == ("reverse_charge", "2645")

  async def test_learns_reverse_charge_booked_on_two_lines_of_one_cost_account_which_averages_to_a_simple_pair(
    self, session: AsyncSession, company: Seeded
  ) -> None:
    count, row = await self._learned_from(session, company, _sie_lines([("1930", -1000), ("6540", 600), ("6540", 400), ("2645", 250), ("2614", -250)]))
    assert count == 1
    assert (row["debit_account"], row["vat_treatment"], row["line_pattern"]) == ("6540", "reverse_charge", None)

  @COUNTERPARTY_HEAD
  async def test_teaches_nothing_from_a_purchase_whose_first_bank_line_is_a_debit(self, session: AsyncSession, company: Seeded) -> None:
    # The template reads it as income.
    lines = _sie_lines([("1930", 100), ("1930", -1100), ("6540", 1000), ("2645", 250), ("2614", -250)])
    assert (await self._learned_from(session, company, lines))[0] == 0
    assert ct.verifikat_template_shape(lines) is None

  @COUNTERPARTY_HEAD
  async def test_leaves_a_counterparty_untaught_when_its_dominant_shape_teaches_nothing_never_its_minority(
    self, session: AsyncSession, company: Seeded
  ) -> None:
    imports = [
      make_sie_voucher(description="Leverantor AB", number=i + 1, lines=_sie_lines([("1930", -1000), ("4010", 1000), ("2645", 250), ("2615", -250)]))
      for i in range(8)
    ]
    others = [
      make_sie_voucher(description="Leverantor AB", number=i + 20, lines=_sie_lines([("1930", -1250), ("5710", 1000), ("2641", 250)])) for i in range(2)
    ]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, [*imports, *others]) == 0

  async def test_still_learns_the_plain_booking_when_one_voucher_of_ten_carries_fiktiv_moms(self, session: AsyncSession, company: Seeded) -> None:
    count, row = await self._learned_from_mix(
      session,
      company,
      [(9, _sie_lines([("1930", -1000), ("6540", 1000)])), (1, _sie_lines([("1930", -1000), ("6540", 1000), ("2645", 250), ("2614", -250)]))],
    )
    assert count == 1
    assert (row["debit_account"], row["vat_treatment"], row["vat_account"], row["line_pattern"]) == ("6540", None, None, None)

  async def test_still_learns_eu_reverse_charge_when_one_voucher_of_ten_booked_12(self, session: AsyncSession, company: Seeded) -> None:
    count, row = await self._learned_from_mix(
      session,
      company,
      [
        (9, _sie_lines([("1930", -1000), ("6540", 1000), ("2645", 250), ("2614", -250)])),
        (1, _sie_lines([("1930", -1000), ("6540", 1000), ("2645", 120), ("2624", -120)])),
      ],
    )
    assert count == 1
    assert (row["debit_account"], row["vat_treatment"], row["vat_account"]) == ("6540", "reverse_charge", "2645")

  @COUNTERPARTY_HEAD
  def test_still_teaches_the_bank_link_door_a_cost_account_booked_on_two_lines_beside_its_basis_pair(self) -> None:
    shape = ct.verifikat_template_shape(
      _sie_lines([("1930", -1000), ("6540", 600), ("6540", 400), ("4535", 1000), ("4598", -1000), ("2645", 250), ("2614", -250)])
    )
    learned = _field(shape, "linePattern")
    assert sorted(e["account"] for e in learned) == ["4535", "4598", "6540", "6540"]
    rc_pair = _field(ct.pattern_replay_plan(learned), "rcPair")
    assert (rc_pair["kind"], rc_pair["rate"]) == ("eu_services", 0.25)

  async def test_learns_reverse_charge_for_counterparties_booked_with_fiktiv_moms(self, session: AsyncSession, company: Seeded) -> None:
    lines = [
      {"account": "1930", "amount": -1000},
      {"account": "4535", "amount": 1000},
      {"account": "2645", "amount": 250},
      {"account": "2614", "amount": -250},
    ]
    row = await self._row(session, company, "Google Cloud EMEA", lines)
    assert row["vat_treatment"] == "reverse_charge"
    assert row["vat_account"] == "2645"
    assert row["debit_account"] == "4535"
    assert row["credit_account"] == "1930"
    # Simple pattern: RC legs are regenerated from the treatment at booking
    assert row["line_pattern"] is None


@pytest.mark.asyncio
class TestWriteFailureVisibility:
  async def test_populate_counts_only_rows_actually_written(self, session: AsyncSession, company: Seeded) -> None:
    await refuse_template_writes(session, 'null value in column "user_id"')
    vouchers = [_two_line("Telia", i + 1, "6212", 1000) for i in range(3)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 0

  async def test_insert_or_update_template_returns_false_on_insert_error(self, session: AsyncSession, company: Seeded) -> None:
    await refuse_template_writes(session, "violates row-level security policy")
    params = _refund_params(debit_account="6200", credit_account="1930", last_seen_date="2024-06-15")
    assert await insert_or_update_template(session, company.company_id, params, None) is False


@pytest.mark.asyncio
class TestUpdateTenancy:
  """Fortknox-only: Accounted's `.eq('id', existing.id)` update was company-scoped by RLS (PLAN §4.2 moves that to the
  app), so a template row of another company handed in as existing_template matches nothing."""

  @pytest.mark.parametrize(
    "overrides",
    [
      pytest.param({"debit_account": "6200"}, id="re-approval"),
      pytest.param({"debit_account": "5410", "occurrence_count": 7, "confidence": 0.9}, id="correction"),
    ],
  )
  async def test_never_updates_another_companys_template(self, session: AsyncSession, company: Seeded, overrides: dict[str, Any]) -> None:
    other = await seed_company(session)
    foreign = await insert_template(session, other.company_id, debit_account="6200", credit_account="1930", occurrence_count=3)
    before = await template_row(session, foreign["id"])
    await insert_or_update_template(session, company.company_id, _params(**overrides), foreign)
    assert await template_row(session, foreign["id"]) == before
    assert await template_rows(session, company.company_id) == []


# ── Runtime dimension learning (default_dimensions) ─────────────────────────

BASE_MAPPING_RESULT: dict[str, Any] = {**MAPPING_RESULT}


@pytest.mark.asyncio
class TestDefaultDimensionsLearning:
  async def test_learns_the_booked_bag_on_a_fresh_template_insert(self, session: AsyncSession, company: Seeded) -> None:
    tx = make_transaction(merchant_name="Spotify AB", date="2026-07-01")
    await upsert_counterparty_template(session, company.company_id, tx, {**BASE_MAPPING_RESULT, "dimensions": {"6": "P001"}}, "user_approved")
    [row] = await template_rows(session, company.company_id)
    assert row["default_dimensions"] == {"6": "P001"}

  async def test_replaces_the_stored_bag_when_a_re_approval_carries_a_new_one(self, session: AsyncSession, company: Seeded) -> None:
    existing = await insert_template(
      session, company.company_id, debit_account="5410", credit_account="1930", occurrence_count=3, default_dimensions={"6": "P001"}
    )
    tx = make_transaction(merchant_name="telia", date="2026-07-01")
    await upsert_counterparty_template(session, company.company_id, tx, {**BASE_MAPPING_RESULT, "dimensions": {"6": "P002"}}, "user_approved")
    assert (await template_row(session, existing["id"]))["default_dimensions"] == {"6": "P002"}

  async def test_an_untagged_booking_never_erases_the_learned_bag(self, session: AsyncSession, company: Seeded) -> None:
    existing = await insert_template(
      session, company.company_id, debit_account="5410", credit_account="1930", occurrence_count=3, default_dimensions={"6": "P001"}
    )
    tx = make_transaction(merchant_name="telia", date="2026-07-01")
    await upsert_counterparty_template(session, company.company_id, tx, BASE_MAPPING_RESULT, "user_approved")
    row = await template_row(session, existing["id"])
    assert row["occurrence_count"] == 4  # the update happened ...
    assert row["default_dimensions"] == {"6": "P001"}  # ... without touching the bag


class TestDefaultDimensionsApplication:
  def test_legacy_single_line_template_match_applies_the_learned_bag(self) -> None:
    template = make_categorization_template(
      debit_account="6200", credit_account="1930", vat_treatment="standard_25", default_dimensions={"1": "KS1", "6": "P001"}
    )
    result = build_mapping_result_from_counterparty_template(_match(template, 0.85), make_transaction(amount=-1250), "enskild_firma")
    assert result["dimensions"] == {"1": "KS1", "6": "P001"}

  def test_a_template_without_a_learned_bag_sets_no_dimensions(self) -> None:
    template = make_categorization_template(debit_account="6200", credit_account="1930")
    result = build_mapping_result_from_counterparty_template(_match(template, 0.85), make_transaction(amount=-1250), "enskild_firma")
    assert "dimensions" not in result

  def test_a_mirrored_refund_keeps_the_learned_bag(self) -> None:
    template = make_categorization_template(debit_account="6200", credit_account="1930", vat_treatment="standard_25", default_dimensions={"6": "P001"})
    result = build_mapping_result_from_counterparty_template(_match(template, 0.85), make_transaction(amount=1250), "enskild_firma")
    assert result["direction_mismatch"] is True
    assert result["dimensions"] == {"6": "P001"}


# ── Reverse-charge basis pair in a SIE-learned line pattern ──────────────────

# What SIE learning stores for a purchase booked 5420 + 4531/4598 + fiktiv moms: the pair kept as business lines, the
# fiktiv moms dropped, and every ratio normalised over all three lines.
SUPABASE_SHAPE: list[dict[str, Any]] = [
  {"account": "4531", "type": "business", "side": "debit", "ratio": 0.3334},
  {"account": "4598", "type": "business", "side": "credit", "ratio": 0.3333},
  {"account": "5420", "type": "business", "side": "debit", "ratio": 0.3333},
]


def _entry(tx: dict[str, Any], result: Any) -> dict[str, Any]:
  lines = build_transaction_entry_lines(tx, result)
  debit_sum, credit_sum = _sums(tx, result)
  return {
    "result": result,
    "lines": [(line["account_number"], Decimal(str(line["debit_amount"])), Decimal(str(line["credit_amount"]))) for line in lines],
    "debits": debit_sum,
    "credits": credit_sum,
  }


def _replay(pattern: list[dict[str, Any]], amount: Any, debit: str = "5420", credit: str = "1930") -> dict[str, Any]:
  template = make_categorization_template(debit_account=debit, credit_account=credit, vat_treatment=None, line_pattern=pattern)
  tx = make_transaction(amount=amount)
  return _entry(tx, build_mapping_result_from_counterparty_template(_match(template, 0.9), tx, "aktiebolag"))


def _settled(pattern: list[dict[str, Any]], amount: Any, chart: Any) -> dict[str, Any]:
  """crm#1096: the booking door settles a learned pair on the cost lines with the chart (reconcileRcBasisWithCostLines)."""
  template = make_categorization_template(debit_account="6540", credit_account="1930", vat_treatment=None, line_pattern=pattern)
  tx = make_transaction(amount=amount)
  return _entry(tx, _reconcile_rc_basis_with_cost_lines(build_mapping_result_from_counterparty_template(_match(template, 0.9), tx, "aktiebolag"), chart))


def _debit_on(lines: list[tuple[str, Decimal, Decimal]], account: str) -> Decimal:
  return next((debit for acc, debit, _ in lines if acc == account), Decimal(0))


class TestReverseChargeBasisPairInALearnedLinePattern:
  @COUNTERPARTY_HEAD
  def test_replays_the_250_kr_supabase_shape_balanced(self) -> None:
    replay = _replay(SUPABASE_SHAPE, -250)
    assert replay["lines"] == [
      ("5420", 250, 0),
      ("2645", Decimal("62.5"), 0),
      ("2614", 0, Decimal("62.5")),
      ("4531", 250, 0),
      ("4598", 0, 250),
      ("1930", 0, 250),
    ]
    assert replay["debits"] == Decimal("562.5")
    assert replay["credits"] == Decimal("562.5")
    # The declaration reads the basis in ruta 22, the output VAT in ruta 30 and the deduction in ruta 48.
    assert ACCOUNT_RUTA["4531"]["box"] == "ruta22"
    assert ACCOUNT_RUTA["2614"]["box"] == "ruta30"
    assert ACCOUNT_RUTA["2645"]["box"] == "ruta48"

  @COUNTERPARTY_HEAD
  def test_keeps_the_learned_accounts_an_eu_services_basis_on_4535_and_a_company_offset_on_4599(self) -> None:
    replay = _replay(
      [
        {"account": "4535", "type": "business", "side": "debit", "ratio": 0.3334},
        {"account": "4599", "type": "business", "side": "credit", "ratio": 0.3333},
        {"account": "6540", "type": "business", "side": "debit", "ratio": 0.3333},
      ],
      -1000,
    )
    assert replay["lines"] == [("6540", 1000, 0), ("2645", 250, 0), ("2614", 0, 250), ("4535", 1000, 0), ("4599", 0, 1000), ("1930", 0, 1000)]
    assert replay["debits"] == replay["credits"]

  @pytest.mark.needs_stub(RC_BASIS_RECONCILE)
  @VAT_ENTRIES_HEAD
  def test_drops_the_learned_pair_beside_a_cost_line_whose_momskod_reports_ruta_20_24_itself(self) -> None:
    settled = _settled(
      [
        {"account": "4535", "type": "business", "side": "debit", "ratio": 0.3334},
        {"account": "4599", "type": "business", "side": "credit", "ratio": 0.3333},
        {"account": "6540", "type": "business", "side": "debit", "ratio": 0.3333},
      ],
      -1000,
      _chart_of({"6540": "reverse_charge_eu_services"}),
    )
    assert settled["lines"] == [("6540", 1000, 0), ("2645", 250, 0), ("2614", 0, 250), ("1930", 0, 1000)]
    assert settled["debits"] == settled["credits"]

  @pytest.mark.needs_stub(RC_BASIS_RECONCILE)
  @VAT_ENTRIES_HEAD
  def test_keeps_the_pair_for_the_share_of_the_purchase_on_cost_lines_that_report_nothing_themselves(self) -> None:
    settled = _settled(
      [
        {"account": "4531", "type": "business", "side": "debit", "ratio": 0.5},
        {"account": "4598", "type": "business", "side": "credit", "ratio": 0.5},
        {"account": "5420", "type": "business", "side": "debit", "ratio": 0.25},
        {"account": "6540", "type": "business", "side": "debit", "ratio": 0.25},
      ],
      -1000,
      _chart_of({"6540": "reverse_charge_non_eu_services"}),
    )
    expected = [("5420", 500, 0), ("6540", 500, 0), ("2645", 250, 0), ("2614", 0, 250), ("4531", 500, 0), ("4598", 0, 500), ("1930", 0, 1000)]
    assert all(line in settled["lines"] for line in expected)
    assert len(settled["lines"]) == 7
    assert settled["debits"] == settled["credits"]

  @pytest.mark.asyncio
  @COUNTERPARTY_HEAD
  async def test_learns_the_shape_from_sie_vouchers_and_replays_it_balanced_on_a_new_amount(self, session: AsyncSession, company: Seeded) -> None:
    lines = _sie_lines([("1930", -250), ("5420", 250), ("4531", 250), ("4598", -250), ("2645", Decimal("62.5")), ("2614", Decimal("-62.5"))])
    vouchers = [make_sie_voucher(description="Supabase", number=i + 1, lines=lines) for i in range(3)]
    assert await populate_templates_from_sie_vouchers(session, company.company_id, vouchers) == 1
    [row] = await template_rows(session, company.company_id)
    learned = row["line_pattern"]
    assert sorted(e["account"] for e in learned) == ["4531", "4598", "5420"]

    replay = _replay(learned, Decimal("-1234.56"))
    expected = [
      ("5420", Decimal("1234.56"), 0),
      ("2645", Decimal("308.64"), 0),
      ("2614", 0, Decimal("308.64")),
      ("4531", Decimal("1234.56"), 0),
      ("4598", 0, Decimal("1234.56")),
      ("1930", 0, Decimal("1234.56")),
    ]
    assert all(line in replay["lines"] for line in expected)
    assert len(replay["lines"]) == 6
    assert replay["debits"] == replay["credits"]

  @pytest.mark.asyncio
  @COUNTERPARTY_HEAD
  async def test_shares_the_payment_over_two_cost_lines_by_their_learned_split(self, session: AsyncSession, company: Seeded) -> None:
    lines = _sie_lines([("1930", -250), ("5420", 150), ("6540", 100), ("4535", 250), ("4598", -250), ("2645", Decimal("62.5")), ("2614", Decimal("-62.5"))])
    vouchers = [make_sie_voucher(description="Hosting Co", number=i + 1, lines=lines) for i in range(3)]
    await populate_templates_from_sie_vouchers(session, company.company_id, vouchers)
    [row] = await template_rows(session, company.company_id)
    replay = _replay(row["line_pattern"], -250)

    # The stored ratios carry four decimals, so the split may move an öre or two.
    assert round_ore(abs(_debit_on(replay["lines"], "5420") - 150)) <= Decimal("0.02")
    assert round_ore(abs(_debit_on(replay["lines"], "6540") - 100)) <= Decimal("0.02")
    assert _debit_on(replay["lines"], "4535") == 250
    assert _debit_on(replay["lines"], "2645") == Decimal("62.5")
    assert replay["debits"] == replay["credits"]

  @COUNTERPARTY_HEAD
  def test_mirrors_the_whole_set_for_a_refund_against_a_purchase_learned_pair(self) -> None:
    replay = _replay(SUPABASE_SHAPE, 250)
    assert replay["result"]["direction_mismatch"] is True
    assert replay["lines"] == [
      ("1930", 250, 0),
      ("5420", 0, 250),
      ("2645", 0, Decimal("62.5")),
      ("2614", Decimal("62.5"), 0),
      ("4531", 0, 250),
      ("4598", 250, 0),
    ]
    assert replay["debits"] == replay["credits"]

  @COUNTERPARTY_HEAD
  def test_reverses_the_set_for_an_incoming_row_against_a_pair_learned_from_a_credit_note(self) -> None:
    replay = _replay(
      [
        {"account": "4515", "type": "business", "side": "credit", "ratio": 0.3334},
        {"account": "4598", "type": "business", "side": "debit", "ratio": 0.3333},
        {"account": "4010", "type": "business", "side": "credit", "ratio": 0.3333},
      ],
      500,
      debit="1930",
      credit="4010",
    )
    assert replay["result"].get("direction_mismatch") is None
    assert replay["lines"] == [("1930", 500, 0), ("4010", 0, 500), ("2645", 0, 125), ("2614", 125, 0), ("4515", 0, 500), ("4598", 500, 0)]
    assert replay["debits"] == replay["credits"]

  @COUNTERPARTY_HEAD
  def test_reads_the_direction_off_the_cost_lines_beside_the_pair(self) -> None:
    assert ct.pattern_direction(SUPABASE_SHAPE) == "expense"

  @COUNTERPARTY_HEAD
  def test_takes_only_a_pair_of_equal_legs_beside_a_cost_line_as_a_basis_pair(self) -> None:
    rc_pair = _field(ct.pattern_replay_plan(SUPABASE_SHAPE), "rcPair")
    assert (_field(rc_pair, "kind"), _field(rc_pair, "rate")) == ("non_eu_services", 0.25)
    patterns: list[list[dict[str, Any]]] = [
      # No cost line beside the pair: nothing to book the payment on.
      [
        {"account": "4531", "type": "business", "side": "debit", "ratio": 0.5},
        {"account": "4599", "type": "business", "side": "credit", "ratio": 0.5},
      ],
      # A cost booked straight on a basis account, with no offset.
      [
        {"account": "4531", "type": "business", "side": "debit", "ratio": 0.6},
        {"account": "6570", "type": "business", "side": "debit", "ratio": 0.4},
      ],
      # Legs of different size are not a statistic pair.
      [
        {"account": "4531", "type": "business", "side": "debit", "ratio": 0.5},
        {"account": "4598", "type": "business", "side": "credit", "ratio": 0.2},
        {"account": "5420", "type": "business", "side": "debit", "ratio": 0.3},
      ],
    ]
    for pattern in patterns:
      plan = ct.pattern_replay_plan(pattern)
      assert _field(plan, "rcPair") is None
      assert _field(plan, "entries") == pattern

  @COUNTERPARTY_HEAD
  def test_scales_a_pattern_that_is_no_pair_but_has_lines_on_both_sides_to_its_net(self) -> None:
    # Legs of different size: no basis pair, but the lines still net to the payment (0.5 + 0.3 - 0.2), not to their
    # sum (crm#1746).
    plan = ct.pattern_replay_plan(
      [
        {"account": "4531", "type": "business", "side": "debit", "ratio": 0.5},
        {"account": "4598", "type": "business", "side": "credit", "ratio": 0.2},
        {"account": "5420", "type": "business", "side": "debit", "ratio": 0.3},
      ]
    )
    assert _field(plan, "rcPair") is None
    assert _field(plan, "netSide") == "debit"
    assert _field(plan, "ratioScale") == pytest.approx(1 / 0.6, abs=1e-10)
    # Legs that cancel out book nothing for the payment: left as stored.
    cancelled = ct.pattern_replay_plan(
      [
        {"account": "4531", "type": "business", "side": "debit", "ratio": 0.5},
        {"account": "4599", "type": "business", "side": "credit", "ratio": 0.5},
      ]
    )
    assert (_field(cancelled, "ratioScale"), _field(cancelled, "netSide")) == (1, None)

  @COUNTERPARTY_HEAD
  def test_leaves_an_ordinary_multi_line_pattern_exactly_as_before(self) -> None:
    domestic: list[dict[str, Any]] = [
      {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
      {"account": "6540", "type": "business", "side": "debit", "ratio": 0.6},
      {"account": "5420", "type": "business", "side": "debit", "ratio": 0.4},
    ]
    plan = ct.pattern_replay_plan(domestic)
    assert [_field(plan, k) for k in ("entries", "ratioScale", "rcPair", "netSide")] == [domestic, 1, None, None]
    assert _replay(domestic, -1250)["lines"] == [("2641", 250, 0), ("6540", 600, 0), ("5420", 400, 0), ("1930", 0, 1250)]


# ── A billing reference glued onto the name (crm#1552) ───────────────────────


def _ms_template(raw: str, **overrides: Any) -> dict[str, Any]:
  return {
    "counterparty_name": normalize_counterparty_name(raw),
    "counterparty_aliases": [raw.lower()],
    "debit_account": "5420",
    "credit_account": "1930",
    "occurrence_count": 1,
    "confidence": calculate_confidence(1),
    **overrides,
  }


def _ms_row(raw: str) -> dict[str, Any]:
  return make_transaction(merchant_name=None, description=raw, original_description=raw, amount=Decimal("-351.28"))


class TestReferenceFreeKey:
  @COUNTERPARTY_HEAD
  def test_drops_a_hyphen_or_hash_glued_reference_that_changes_every_charge(self) -> None:
    assert ct.reference_free_key("Microsoft-G194") == "microsoft"
    assert ct.reference_free_key("Microsoft-G187") == "microsoft"
    assert ct.reference_free_key("MICROSOFT#G148769733,MSBILL.INFO,IE Kortköp") == ct.reference_free_key("MICROSOFT#G172227015,MSBILL.INFO,IE Kortköp")

  @COUNTERPARTY_HEAD
  def test_keeps_names_whose_short_code_is_identity_and_names_without_one(self) -> None:
    assert ct.reference_free_key("OK-Q8 BANK") == normalize_counterparty_name("OK-Q8 BANK")
    assert ct.reference_free_key("7-Eleven") == normalize_counterparty_name("7-Eleven")
    assert ct.reference_free_key("Telia Sverige AB") == "telia sverige"

  def test_leaves_the_persisted_key_as_it_was(self) -> None:
    assert normalize_counterparty_name("Microsoft-G194") == "microsoftg194"


@pytest.mark.asyncio
class TestFindAcrossABillingReference:
  @COUNTERPARTY_HEAD
  async def test_finds_the_template_learned_from_the_name_without_a_reference(self, session: AsyncSession, company: Seeded) -> None:
    ms = await insert_template(session, company.company_id, **_ms_template("Microsoft AB"))
    match = await find_counterparty_template(session, company.company_id, _ms_row("Microsoft-G194"))
    assert match is not None
    assert match.template["id"] == ms["id"]
    assert match.match_method == "exact_normalized"

  @COUNTERPARTY_HEAD
  async def test_finds_the_template_learned_from_another_months_reference(self, session: AsyncSession, company: Seeded) -> None:
    ms = await insert_template(session, company.company_id, **_ms_template("Microsoft-G140021900"))
    match = await find_counterparty_template(session, company.company_id, _ms_row("Microsoft-G146870342"))
    assert match is not None
    assert match.template["id"] == ms["id"]
    assert match.match_method == "exact_normalized"

  @COUNTERPARTY_HEAD
  async def test_finds_a_referenced_template_for_the_same_name_without_a_reference(self, session: AsyncSession, company: Seeded) -> None:
    ms = await insert_template(session, company.company_id, **_ms_template("Microsoft-G140021900"))
    match = await find_counterparty_template(session, company.company_id, _ms_row("MICROSOFT"))
    assert match is not None
    assert match.template["id"] == ms["id"]

  async def test_never_ties_two_names_by_the_reference_they_share_the_shape_of(self, session: AsyncSession, company: Seeded) -> None:
    await insert_template(session, company.company_id, **_ms_template("Adobe-G1234567"))
    assert await find_counterparty_template(session, company.company_id, _ms_row("Microsoft-G7654321")) is None


@pytest.mark.asyncio
class TestUpsertAcrossABillingReference:
  @COUNTERPARTY_HEAD
  async def test_counts_next_months_row_on_the_template_instead_of_starting_a_new_one(self, session: AsyncSession, company: Seeded) -> None:
    old = await insert_template(session, company.company_id, **_ms_template("Microsoft-G140021900"))
    booked = {**MAPPING_RESULT, "debit_account": "5420"}

    await upsert_counterparty_template(session, company.company_id, _ms_row("Microsoft-G146870342"), booked, "user_approved")

    rows = await template_rows(session, company.company_id)
    assert [r["id"] for r in rows] == [old["id"]]
    assert rows[0]["occurrence_count"] == 2
    assert rows[0]["counterparty_aliases"] == ["microsoft-g140021900", "microsoftg146870342", "microsoft-g146870342"]
