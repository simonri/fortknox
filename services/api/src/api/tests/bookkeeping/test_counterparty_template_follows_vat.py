"""Port of src/lib/bookkeeping/__tests__/counterparty-template-follows-vat.test.ts (55 cases).

A learned single pair replays its stored moms (vat_treatment) on the next row. A booking on the template's own accounts
with another kind of moms is the person saying the stored moms is wrong, as a booking on another account says the
stored account is wrong: the template follows the booking instead of counting it as one more approval of the old moms.
A reverse-charge purchase from outside the EU teaches no pair (the replay would book the EU basis, crm#1028), but it
still takes an occurrence back from a habit it rejects.

As in test_counterparty_templates.py, the TS's queued template rows are rows of categorization_templates and what the
TS read off the update payload is read back from the row: a key the payload left out is the stored value unchanged.
The subject is counterparty-templates.ts at f55bc8614 (bookkeeping.delta.19): its head-only names (learned_moms,
has_unknown_vat, reviews_unknown_vat, verifikat_template_shape, unlearn_counterparty_template, the vat_registered and
moms_as_template params, upsert's booked_on_template_id / vat_registered options) are read off the module by name,
and every case the port at the previous pin does not answer yet is a strict xfail until that chunk closes.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import counterparty_templates as ct
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.counterparty_templates import (
  CounterpartyTemplateMatch,
  TemplateUpsertParams,
  build_mapping_result_from_counterparty_template,
  calculate_confidence,
  insert_or_update_template,
  upsert_counterparty_template,
)
from api.tests.bookkeeping.counterparty_db import insert_template, template_row, template_rows
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.tests.fixtures.pg import seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

HEAD = behind_pin("files", "src/lib/bookkeeping/counterparty-templates.ts", "the template follows the booked moms (bookkeeping.delta.19)")

SAAS_PAIR = {"debit_account": "5420", "credit_account": "1930"}


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def head(name: str) -> Any:
  """A name counterparty_templates has only at f55bc8614."""
  return getattr(ct, name)


def reverse_charge_purchase(merchant: str, kind: str, cost_account: str) -> tuple[dict[str, Any], dict[str, Any]]:
  tx = make_transaction(merchant_name=merchant, amount=-250, date="2026-11-03")
  booked = dict(build_mapping_result_from_category("expense_software", tx, True, "aktiebolag", "reverse_charge", None, None, kind))  # type: ignore[arg-type]
  booked["debit_account"] = cost_account
  return tx, booked


# ── insertOrUpdateTemplate: the moms of a booking on the template's own pair ─────────────────────────────────

PARAMS: dict[str, Any] = {
  "counterparty_name": "saas vendor",
  "aliases": ["saas vendor"],
  "debit_account": "5420",
  "credit_account": "1930",
  "vat_treatment": "reverse_charge",
  "vat_account": "2645",
  "category": None,
  "occurrence_count": 1,
  "confidence": 0.45,
  "last_seen_date": "2026-11-03",
  "source": "user_approved",
}

RATED_PATTERN = [
  {"account": "5420", "side": "debit", "type": "business", "ratio": 1},
  {"account": "2641", "side": "debit", "type": "vat", "vat_rate": 0.25},
]


async def learn(session: AsyncSession, held: dict[str, Any], **overrides: Any) -> tuple[dict[str, Any], dict[str, Any]]:
  """Insert the held template in a company of its own, learn the booking onto it, and return (before, after)."""
  company = await seed_company(session)
  existing = await insert_template(session, company.company_id, **{"occurrence_count": 1, "corrections": 0, **held})
  values = {**PARAMS, **overrides}
  if "line_pattern" in overrides:
    values["line_pattern_set"] = True
  await insert_or_update_template(session, company.company_id, TemplateUpsertParams(**values), existing)
  return existing, await template_row(session, existing["id"])


def unchanged(before: dict[str, Any], after: dict[str, Any], *columns: str) -> None:
  assert {c: after[c] for c in columns} == {c: before[c] for c in columns}


@pytest.mark.asyncio
class TestInsertOrUpdateTemplateMomsOnTheOwnPair:
  @HEAD
  async def test_reverse_charge_on_a_pair_learned_without_moms_is_a_correction(self, session: AsyncSession) -> None:
    _, row = await learn(session, {**SAAS_PAIR, "vat_treatment": None, "vat_account": None, "occurrence_count": 3})
    assert (row["vat_treatment"], row["vat_account"], row["occurrence_count"], row["corrections"]) == ("reverse_charge", "2645", 1, 1)

  @HEAD
  async def test_a_rate_on_a_reverse_charge_pair_is_a_correction(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "reverse_charge", "vat_account": "2645", "occurrence_count": 2}
    _, row = await learn(session, held, vat_treatment="standard_25", vat_account="2641")
    assert (row["vat_treatment"], row["vat_account"], row["occurrence_count"], row["corrections"]) == ("standard_25", "2641", 1, 1)

  @HEAD
  async def test_a_booking_without_moms_is_a_correction_of_a_reverse_charge_pair(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "reverse_charge", "vat_account": "2645", "occurrence_count": 2}
    _, row = await learn(session, held, vat_treatment=None, vat_account=None)
    assert (row["vat_treatment"], row["occurrence_count"], row["corrections"]) == (None, 1, 1)

  async def test_a_booking_without_moms_re_approves_a_rated_pair_for_a_company_not_vat_registered(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "standard_25", "vat_account": "2641", "occurrence_count": 8}
    before, row = await learn(session, held, vat_treatment=None, vat_account=None)
    assert row["occurrence_count"] == 9
    unchanged(before, row, "corrections", "vat_treatment")

  @HEAD
  async def test_another_rate_is_a_correction_the_whole_booking_is_compared_moms_included(self, session: AsyncSession) -> None:
    held = {"debit_account": "5800", "credit_account": "1930", "vat_treatment": "reduced_12", "vat_account": "2641", "occurrence_count": 6}
    _, row = await learn(session, held, debit_account="5800", vat_treatment="standard_25", vat_account="2641")
    assert (row["vat_treatment"], row["occurrence_count"], row["corrections"]) == ("standard_25", 1, 1)

  @HEAD
  async def test_unknown_moms_on_a_pair_learned_without_moms_is_a_correction(self, session: AsyncSession) -> None:
    held = {"debit_account": "5010", "credit_account": "1930", "vat_treatment": None, "vat_account": None, "occurrence_count": 7}
    _, row = await learn(session, held, debit_account="5010", vat_treatment="unknown", vat_account="2641")
    assert (row["vat_treatment"], row["vat_account"], row["occurrence_count"], row["corrections"]) == ("unknown", "2641", 1, 1)

  @HEAD
  async def test_a_booking_without_moms_corrects_a_rated_pair_when_the_company_is_vat_registered(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "standard_25", "vat_account": "2641", "occurrence_count": 8}
    _, row = await learn(session, held, vat_treatment=None, vat_account=None, vat_registered=True)
    assert (row["vat_treatment"], row["occurrence_count"], row["corrections"]) == (None, 1, 1)

  @HEAD
  async def test_a_booking_without_moms_corrects_a_pair_whose_moms_is_unknown(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "unknown", "vat_account": "2641", "occurrence_count": 2}
    _, row = await learn(session, held, vat_treatment=None, vat_account=None)
    assert (row["vat_treatment"], row["occurrence_count"], row["corrections"]) == (None, 1, 1)

  @HEAD
  async def test_the_templates_own_replay_is_no_correction_a_pair_with_unknown_moms_stays_unknown(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "unknown", "vat_account": "2641", "occurrence_count": 2}
    before, row = await learn(session, held, vat_treatment=None, vat_account=None, moms_as_template=True)
    assert row["occurrence_count"] == 3
    unchanged(before, row, "vat_treatment", "corrections")

  async def test_unknown_moms_again_on_a_pair_whose_moms_is_unknown_is_a_re_approval(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "unknown", "vat_account": "2641", "occurrence_count": 2}
    before, row = await learn(session, held, vat_treatment="unknown", vat_account="2641")
    assert row["occurrence_count"] == 3
    unchanged(before, row, "vat_treatment")

  async def test_the_same_moms_on_the_same_accounts_stays_a_re_approval(self, session: AsyncSession) -> None:
    before, row = await learn(session, {**SAAS_PAIR, "vat_treatment": "reverse_charge", "vat_account": "2645", "occurrence_count": 3})
    assert row["occurrence_count"] == 4
    unchanged(before, row, "corrections", "vat_treatment")

  @HEAD
  async def test_an_sie_import_with_other_moms_on_the_same_accounts_is_a_correction(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "reverse_charge", "vat_account": "2645", "occurrence_count": 2, "source": "user_approved"}
    _, row = await learn(session, held, vat_treatment=None, vat_account=None, source="sie_import", occurrence_count=5)
    assert (row["occurrence_count"], row["corrections"], row["vat_treatment"], row["source"]) == (5, 1, None, "user_approved")

  @HEAD
  async def test_sie_history_of_unknown_moms_corrects_a_template_learned_without_moms(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": None, "vat_account": None, "occurrence_count": 3}
    _, row = await learn(session, held, vat_treatment="unknown", vat_account="2641", source="sie_import", occurrence_count=9)
    assert (row["occurrence_count"], row["corrections"], row["vat_treatment"]) == (9, 1, "unknown")

  @HEAD
  async def test_sie_history_at_6_corrects_a_12_template_instead_of_moving_its_last_seen_date(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "reduced_12", "vat_account": "2641", "occurrence_count": 4, "last_seen_date": "2026-02-10"}
    _, row = await learn(session, held, vat_treatment="reduced_6", vat_account="2641", source="sie_import", occurrence_count=6, last_seen_date="2026-05-31")
    assert (row["occurrence_count"], row["corrections"], row["vat_treatment"]) == (6, 1, "reduced_6")

  async def test_sie_history_without_moms_re_approves_a_25_pair_for_a_company_not_known_to_be_registered(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "standard_25", "vat_account": "2641", "occurrence_count": 2, "source": "user_approved"}
    before, row = await learn(session, held, vat_treatment=None, vat_account=None, line_pattern=None, source="sie_import", occurrence_count=3)
    assert row["occurrence_count"] == 5
    unchanged(before, row, "vat_treatment", "vat_account")

  @HEAD
  async def test_sie_history_without_moms_corrects_a_25_pair_for_a_vat_registered_company(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "standard_25", "vat_account": "2641", "occurrence_count": 2}
    _, row = await learn(session, held, vat_treatment=None, vat_account=None, line_pattern=None, source="sie_import", occurrence_count=3, vat_registered=True)
    assert (row["occurrence_count"], row["corrections"], row["vat_treatment"]) == (3, 1, None)

  @HEAD
  async def test_a_re_approval_that_writes_a_pattern_writes_its_moms_fields_beside_it(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": None, "vat_account": None, "occurrence_count": 3, "line_pattern": RATED_PATTERN}
    before, row = await learn(
      session, held, vat_treatment="standard_25", vat_account="2641", line_pattern=RATED_PATTERN, source="sie_import", occurrence_count=2
    )
    assert (row["occurrence_count"], row["line_pattern"], row["vat_treatment"], row["vat_account"]) == (5, RATED_PATTERN, "standard_25", "2641")
    unchanged(before, row, "corrections")

  async def test_a_pattern_template_is_compared_on_the_moms_of_its_pattern_not_its_field(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": None, "vat_account": None, "occurrence_count": 3, "line_pattern": RATED_PATTERN}
    before, row = await learn(session, held, vat_treatment="standard_25", vat_account="2641")
    assert row["occurrence_count"] == 4
    unchanged(before, row, "corrections")

  @HEAD
  async def test_a_booking_without_moms_leaves_a_pattern_of_several_rated_moms_lines_alone_unless_vat_registered(self, session: AsyncSession) -> None:
    sales_pattern = [
      {"account": "3001", "side": "credit", "type": "business", "ratio": 0.5},
      {"account": "3002", "side": "credit", "type": "business", "ratio": 0.5},
      {"account": "2611", "side": "credit", "type": "vat", "vat_rate": 0.25},
      {"account": "2621", "side": "credit", "type": "vat", "vat_rate": 0.12},
    ]
    held = {
      "debit_account": "1930",
      "credit_account": "3001",
      "vat_treatment": "standard_25",
      "vat_account": "2611",
      "occurrence_count": 4,
      "line_pattern": sales_pattern,
    }
    booking = {"debit_account": "1930", "credit_account": "3001", "vat_treatment": None, "vat_account": None}
    before, kept = await learn(session, held, **booking)
    assert kept["occurrence_count"] == 5
    unchanged(before, kept, "line_pattern")
    _, corrected = await learn(session, held, **booking, vat_registered=True)
    assert (corrected["occurrence_count"], corrected["corrections"], corrected["line_pattern"]) == (1, 1, None)

  @HEAD
  async def test_other_moms_on_a_pattern_template_is_a_correction_that_replaces_the_pattern(self, session: AsyncSession) -> None:
    _, row = await learn(session, {**SAAS_PAIR, "vat_treatment": None, "vat_account": None, "occurrence_count": 3, "line_pattern": RATED_PATTERN})
    assert (row["vat_treatment"], row["occurrence_count"], row["corrections"], row["line_pattern"]) == ("reverse_charge", 1, 1, None)


# ── upsertCounterpartyTemplate: the moms is read off the booked amounts ─────────────────────────────────────


def stated_moms_purchase(merchant: str, amount: float, moms: float, account: str = "5010") -> tuple[dict[str, Any], dict[str, Any]]:
  """A purchase booked with its underlag's moms: 2641 states no rate in its text."""
  tx = make_transaction(merchant_name=merchant, amount=-amount, date="2026-10-27")
  booked = dict(build_mapping_result_from_category("expense_other", tx, True, "aktiebolag", "standard_25", moms, None))
  booked["debit_account"] = account
  return tx, booked


async def upsert(
  session: AsyncSession, held: dict[str, Any] | None, tx: dict[str, Any], booked: dict[str, Any], **options: Any
) -> tuple[UUID, dict[str, Any] | None]:
  """The company's template (if any) learned from the booking; returns (company, the held row) for reading back."""
  company = await seed_company(session)
  existing = await insert_template(session, company.company_id, **held) if held is not None else None
  if existing is not None and options.get("booked_on_template_id") == "held":
    options["booked_on_template_id"] = existing["id"]
  await upsert_counterparty_template(session, company.company_id, tx, booked, "user_approved", **options)
  return company.company_id, existing


@pytest.mark.asyncio
class TestUpsertReadsMomsOffTheAmounts:
  @HEAD
  async def test_a_mixed_invoices_moms_125_on_725_is_learned_as_unknown(self, session: AsyncSession) -> None:
    tx, booked = stated_moms_purchase("FORRADSHYRA AB", 725, 125)
    assert [(line["account_number"], line["debit_amount"]) for line in booked["vat_lines"]] == [("2641", 125)]
    company_id, _ = await upsert(session, None, tx, booked)
    [row] = await template_rows(session, company_id)
    assert (row["vat_treatment"], row["vat_account"], row["debit_account"]) == ("unknown", "2641", "5010")

  @HEAD
  async def test_a_booking_with_moms_corrects_a_pair_learned_without_it(self, session: AsyncSession) -> None:
    tx, booked = stated_moms_purchase("FORRADSHYRA AB", 725, 125)
    held = {"counterparty_name": "forradshyra", "debit_account": "5010", "credit_account": "1930", "vat_treatment": None, "vat_account": None}
    _, existing = await upsert(session, {**held, "occurrence_count": 7, "corrections": 0}, tx, booked)
    assert existing is not None
    row = await template_row(session, existing["id"])
    assert (row["vat_treatment"], row["vat_account"], row["occurrence_count"], row["corrections"]) == ("unknown", "2641", 1, 1)

  @HEAD
  async def test_an_underlags_moms_at_12_reads_as_12_off_the_amounts(self, session: AsyncSession) -> None:
    # 12 % of the net 647,32 kr is 77,68 kr; the line says "enligt underlag", not 12 %.
    tx, booked = stated_moms_purchase("RESTAURANG X", 725, 77.68, "5800")
    assert booked["vat_lines"][0]["description"] == "Ingående moms (enligt underlag)"
    # The TS mock answered the lookup whatever the key; the real key of "RESTAURANG X" drops the trailing initial.
    held = {
      "counterparty_name": "restaurang",
      "debit_account": "5800",
      "credit_account": "1930",
      "vat_treatment": "reduced_12",
      "vat_account": "2641",
      "occurrence_count": 6,
    }
    _, existing = await upsert(session, held, tx, booked)
    assert existing is not None
    row = await template_row(session, existing["id"])
    assert row["occurrence_count"] == 7
    unchanged(existing, row, "vat_treatment")

  @HEAD
  async def test_a_25_booking_on_a_pair_whose_moms_is_unknown_is_a_correction_to_25(self, session: AsyncSession) -> None:
    tx, booked = stated_moms_purchase("FORRADSHYRA AB", 725, 145)
    held = {"counterparty_name": "forradshyra", "debit_account": "5010", "credit_account": "1930", "vat_treatment": "unknown", "vat_account": "2641"}
    _, existing = await upsert(session, {**held, "occurrence_count": 2, "corrections": 0}, tx, booked)
    assert existing is not None
    row = await template_row(session, existing["id"])
    assert (row["vat_treatment"], row["occurrence_count"], row["corrections"]) == ("standard_25", 1, 1)

  @HEAD
  async def test_booked_on_the_template_itself_a_pair_with_unknown_moms_stays_unknown(self, session: AsyncSession) -> None:
    held = {
      "counterparty_name": "forradshyra",
      "debit_account": "5010",
      "credit_account": "1930",
      "vat_treatment": "unknown",
      "vat_account": "2641",
      "occurrence_count": 2,
    }
    tx = make_transaction(merchant_name="FORRADSHYRA AB", amount=-725, date="2026-11-26")
    booked = dict(
      build_mapping_result_from_counterparty_template(
        CounterpartyTemplateMatch(make_categorization_template(**held), "exact_alias", 0.6), tx, "aktiebolag", True
      )
    )
    assert booked["vat_lines"] == []
    _, existing = await upsert(session, held, tx, booked, booked_on_template_id="held", vat_registered=True)
    assert existing is not None
    row = await template_row(session, existing["id"])
    assert row["occurrence_count"] == 3
    unchanged(existing, row, "vat_treatment")


# ── buildMappingResultFromCounterpartyTemplate: unknown moms is never booked as none on its own ──────────────


def replay(**template: Any) -> Any:
  tx = make_transaction(merchant_name="FORRADSHYRA AB", amount=-725)
  return build_mapping_result_from_counterparty_template(
    CounterpartyTemplateMatch(make_categorization_template(**template), "exact_alias", 0.9), tx, "aktiebolag", True
  )


class TestReplayOfUnknownMoms:
  @HEAD
  def test_a_pair_with_unknown_moms_books_no_moms_line_and_asks_for_a_review(self) -> None:
    result = replay(debit_account="5010", credit_account="1930", vat_treatment="unknown", vat_account="2641", occurrence_count=9)
    assert result["vat_lines"] == []
    assert result["requires_review"] is True

  @HEAD
  def test_a_pattern_with_a_moms_line_without_a_rate_asks_for_a_review(self) -> None:
    result = replay(
      debit_account="5010",
      credit_account="1930",
      vat_treatment="unknown",
      line_pattern=[
        {"account": "5010", "type": "business", "side": "debit", "ratio": 0.6},
        {"account": "5060", "type": "business", "side": "debit", "ratio": 0.4},
        {"account": "2641", "type": "vat", "side": "debit"},
      ],
    )
    assert result["requires_review"] is True
    assert not any(line["account_number"] == "2641" for line in result["vat_lines"])

  def test_a_rated_pair_still_books_its_moms_without_a_review(self) -> None:
    result = replay(debit_account="5010", credit_account="1930", vat_treatment="standard_25", vat_account="2641", occurrence_count=9)
    assert [(line["account_number"], line["debit_amount"]) for line in result["vat_lines"]] == [("2641", 145)]
    assert result["requires_review"] is False


# ── verifikatTemplateShape: a voucher's moms of no one rate ─────────────────────────────────────────────────


def shape(*lines: tuple[str, float]) -> Any:
  return head("verifikat_template_shape")([{"account": account, "amount": amount} for account, amount in lines])


def vat_entries(result: Any) -> list[dict[str, Any]]:
  return [entry for entry in result["line_pattern"] if entry["type"] == "vat"]


class TestVerifikatTemplateShape:
  @HEAD
  def test_reads_it_as_unknown_on_the_moms_account_never_dropping_the_moms_line(self) -> None:
    result = shape(("1930", -725), ("5010", 600), ("2641", 125))
    assert {k: result[k] for k in ("debit_account", "credit_account", "vat_treatment", "vat_account", "account_set")} == {
      "debit_account": "5010",
      "credit_account": "1930",
      "vat_treatment": "unknown",
      "vat_account": "2641",
      "account_set": "2641+5010",
    }

  @HEAD
  def test_still_reads_a_clean_25_voucher_as_25(self) -> None:
    result = shape(("1930", -725), ("5010", 580), ("2641", 145))
    assert (result["vat_treatment"], result["vat_account"]) == ("standard_25", "2641")

  @HEAD
  def test_reads_utgaende_moms_at_the_rate_its_account_names_a_payout_with_a_fee_stays_25(self) -> None:
    result = shape(("1930", 970), ("6570", 30), ("3001", -800), ("2611", -200))
    assert result["vat_treatment"] == "standard_25"
    assert vat_entries(result) == [{"account": "2611", "type": "vat", "side": "credit", "vat_rate": 0.25}]

  @HEAD
  def test_reads_two_2641_lines_as_one_moms(self) -> None:
    result = shape(("1930", -1000), ("4010", 400), ("2641", 100), ("5410", 400), ("2641", 100))
    assert result["vat_treatment"] == "standard_25"
    assert vat_entries(result) == [{"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25}]

  @HEAD
  def test_reads_2641_beside_another_moms_account_as_unknown(self) -> None:
    assert shape(("1930", -1000), ("4010", 800), ("2641", 250), ("2611", -50))["vat_treatment"] == "unknown"


class TestReviewsUnknownVat:
  @HEAD
  def test_asks_for_the_moms_of_an_unknown_moms_template_unless_the_company_is_known_not_to_book_moms(self) -> None:
    reviews = head("reviews_unknown_vat")
    unknown = {"vat_treatment": "unknown", "line_pattern": None}
    assert reviews(unknown, True) is True
    assert reviews(unknown, None) is True
    assert reviews(unknown, False) is False
    assert reviews({"vat_treatment": "standard_25", "line_pattern": None}, True) is False


class TestLearnedMomsAndHasUnknownVat:
  @HEAD
  def test_reads_a_pair_off_its_field_and_a_pattern_off_its_moms_lines(self) -> None:
    learned = head("learned_moms")
    assert learned({"vat_treatment": None, "line_pattern": None}) == "none"
    assert learned({"vat_treatment": "exempt", "line_pattern": None}) == "none"
    assert learned({"vat_treatment": "reduced_12", "line_pattern": None}) == "reduced_12"
    assert learned({"vat_treatment": "reverse_charge_domestic", "line_pattern": None}) == "reverse_charge"
    assert learned({"vat_treatment": "unknown", "line_pattern": None}) == "unknown"
    rated = [{"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.06}, {"account": "4010", "type": "business", "side": "debit", "ratio": 1}]
    assert learned({"vat_treatment": None, "line_pattern": rated}) == "reduced_6"
    unrated = [{"account": "2641", "type": "vat", "side": "debit"}, {"account": "4010", "type": "business", "side": "debit", "ratio": 1}]
    assert learned({"vat_treatment": "standard_25", "line_pattern": unrated}) == "unknown"

  @HEAD
  def test_a_template_is_unknown_moms_only_when_its_moms_could_not_be_read(self) -> None:
    has_unknown = head("has_unknown_vat")
    assert has_unknown({"vat_treatment": "unknown", "line_pattern": None}) is True
    assert has_unknown({"vat_treatment": None, "line_pattern": None}) is False
    assert has_unknown({"vat_treatment": "standard_25", "line_pattern": None}) is False


# ── upsertCounterpartyTemplate: a booking whose moms contradicts the learned pair ────────────────────────────


@pytest.mark.asyncio
class TestUpsertMomsContradictsTheLearnedPair:
  @HEAD
  async def test_an_eu_reverse_charge_purchase_on_a_pair_learned_without_moms_teaches_reverse_charge(self, session: AsyncSession) -> None:
    tx, booked = reverse_charge_purchase("ANTHROPIC IRELAND", "eu_services", "5420")
    held = {"counterparty_name": "anthropic ireland", **SAAS_PAIR, "vat_treatment": None, "vat_account": None, "occurrence_count": 2, "corrections": 0}
    _, existing = await upsert(session, held, tx, booked)
    assert existing is not None
    row = await template_row(session, existing["id"])
    assert (row["vat_treatment"], row["occurrence_count"], row["corrections"]) == ("reverse_charge", 1, 1)

  @HEAD
  async def test_a_non_eu_reverse_charge_purchase_takes_an_occurrence_back_from_a_template_on_another_account(self, session: AsyncSession) -> None:
    tx, booked = reverse_charge_purchase("CLOUDFLARE", "non_eu_services", "5420")
    assert "4531" in [line["account_number"] for line in booked["vat_lines"]]
    held = {"counterparty_name": "cloudflare", "debit_account": "6110", "credit_account": "1930", "vat_treatment": None, "occurrence_count": 2}
    company_id, existing = await upsert(session, held, tx, booked)
    assert existing is not None
    [row] = await template_rows(session, company_id)
    assert (row["id"], row["occurrence_count"], row["confidence"]) == (existing["id"], 1, float(calculate_confidence(1)))
    unchanged(existing, row, "debit_account", "vat_treatment", "corrections", "is_active")

  @HEAD
  async def test_switches_off_a_template_on_the_same_account_without_moms_when_its_last_occurrence_comes_off(self, session: AsyncSession) -> None:
    tx, booked = reverse_charge_purchase("GitHub", "non_eu_services", "5420")
    _, existing = await upsert(session, {"counterparty_name": "github", **SAAS_PAIR, "vat_treatment": None, "occurrence_count": 1}, tx, booked)
    assert existing is not None
    row = await template_row(session, existing["id"])
    assert row["is_active"] is False
    unchanged(existing, row, "occurrence_count", "vat_treatment")

  @HEAD
  async def test_a_habit_with_a_long_history_loses_one_occurrence_not_the_template(self, session: AsyncSession) -> None:
    tx, booked = reverse_charge_purchase("ATLASSIAN", "non_eu_services", "5420")
    _, existing = await upsert(session, {"counterparty_name": "atlassian", **SAAS_PAIR, "vat_treatment": None, "occurrence_count": 10}, tx, booked)
    assert existing is not None
    row = await template_row(session, existing["id"])
    assert (row["occurrence_count"], row["confidence"], row["is_active"]) == (9, float(calculate_confidence(9)), True)

  @HEAD
  async def test_leaves_a_reverse_charge_template_on_another_account(self, session: AsyncSession) -> None:
    """It may be right for the same name's EU purchases."""
    tx, booked = reverse_charge_purchase("GOOGLE", "non_eu_services", "6540")
    held = {"counterparty_name": "google", **SAAS_PAIR, "vat_treatment": "reverse_charge", "vat_account": "2645", "occurrence_count": 1}
    company_id, existing = await upsert(session, held, tx, booked)
    assert await template_rows(session, company_id) == [existing]

  @HEAD
  async def test_leaves_a_template_that_already_books_reverse_charge_on_the_same_account(self, session: AsyncSession) -> None:
    tx, booked = reverse_charge_purchase("GitHub", "non_eu_services", "5420")
    held = {"counterparty_name": "github", **SAAS_PAIR, "vat_treatment": "reverse_charge", "vat_account": "2645"}
    company_id, existing = await upsert(session, held, tx, booked)
    assert await template_rows(session, company_id) == [existing]

  @HEAD
  @pytest.mark.parametrize("held", [{"mode": "auto"}, {"is_active": False}], ids=["a rule set to book on its own", "a switched-off template"])
  async def test_leaves_a_rule_the_person_set_to_book_on_its_own_and_a_switched_off_template(self, session: AsyncSession, held: dict[str, Any]) -> None:
    tx, booked = reverse_charge_purchase("GitHub", "non_eu_services", "5420")
    company_id, existing = await upsert(session, {"counterparty_name": "github", **SAAS_PAIR, "vat_treatment": None, **held}, tx, booked)
    assert await template_rows(session, company_id) == [existing]

  @HEAD
  @pytest.mark.parametrize(
    "pair",
    [{"debit_account": "2440", "credit_account": "1930"}, {"debit_account": "1940", "credit_account": "1930"}],
    ids=["a supplier payment", "a transfer"],
  )
  async def test_leaves_a_template_that_is_not_an_expense(self, session: AsyncSession, pair: dict[str, str]) -> None:
    tx, booked = reverse_charge_purchase("GitHub", "non_eu_services", "5420")
    company_id, existing = await upsert(session, {"counterparty_name": "github", **pair, "vat_treatment": None, "occurrence_count": 1}, tx, booked)
    assert await template_rows(session, company_id) == [existing]

  @HEAD
  async def test_writes_nothing_when_no_template_holds_the_counterparty(self, session: AsyncSession) -> None:
    tx, booked = reverse_charge_purchase("GitHub", "non_eu_services", "5420")
    company_id, _ = await upsert(session, None, tx, booked)
    assert await template_rows(session, company_id) == []


# ── unlearnCounterpartyTemplate: only what the template holds now ──────────────────────────────────────────

BANK_ROW = {"merchant_name": "GitHub", "original_description": "GitHub", "description": "GitHub"}
WITHOUT_MOMS = [
  {"account_number": "5420", "debit_amount": Decimal("40.72"), "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": Decimal("40.72")},
]


async def unlearn(session: AsyncSession, held: dict[str, Any], lines: list[dict[str, Any]], *registered: bool) -> tuple[Any, dict[str, Any], dict[str, Any]]:
  """The company's github template unlearned by a booking; returns (outcome, before, after)."""
  company = await seed_company(session)
  existing = await insert_template(session, company.company_id, counterparty_name="github", **held)
  outcome = await head("unlearn_counterparty_template")(session, company.company_id, BANK_ROW, lines, *registered)
  return outcome, existing, await template_row(session, existing["id"])


@pytest.mark.asyncio
class TestUnlearnCounterpartyTemplate:
  @HEAD
  async def test_an_old_booking_without_moms_does_not_switch_off_a_template_since_corrected_to_reverse_charge(self, session: AsyncSession) -> None:
    outcome, before, after = await unlearn(
      session, {**SAAS_PAIR, "vat_treatment": "reverse_charge", "vat_account": "2645", "occurrence_count": 1}, WITHOUT_MOMS
    )
    assert outcome is None
    assert after == before

  @HEAD
  async def test_a_booking_without_moms_still_takes_its_occurrence_back_from_a_template_without_moms(self, session: AsyncSession) -> None:
    outcome, _, _ = await unlearn(session, {**SAAS_PAIR, "vat_treatment": None, "occurrence_count": 1}, WITHOUT_MOMS)
    assert outcome == "deactivated"

  @HEAD
  async def test_a_booking_without_moms_takes_its_occurrence_back_from_a_rated_template_not_vat_registered(self, session: AsyncSession) -> None:
    outcome, _, _ = await unlearn(session, {**SAAS_PAIR, "vat_treatment": "standard_25", "vat_account": "2641", "occurrence_count": 4}, WITHOUT_MOMS)
    assert outcome == "decremented"

  @HEAD
  async def test_for_a_vat_registered_company_an_old_booking_without_moms_does_not_switch_off_a_rated_template(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "standard_25", "vat_account": "2641", "occurrence_count": 1}
    outcome, before, after = await unlearn(session, held, WITHOUT_MOMS, True)
    assert outcome is None
    assert after == before

  @HEAD
  async def test_for_a_company_not_vat_registered_a_booking_without_moms_is_an_unknown_moms_templates_own(self, session: AsyncSession) -> None:
    held = {**SAAS_PAIR, "vat_treatment": "unknown", "vat_account": "2641", "occurrence_count": 2}
    outcome, _, _ = await unlearn(session, held, WITHOUT_MOMS, False)
    assert outcome == "decremented"

  @HEAD
  async def test_an_old_booking_without_moms_does_not_switch_off_a_template_since_corrected_to_unknown_moms(self, session: AsyncSession) -> None:
    outcome, before, after = await unlearn(session, {**SAAS_PAIR, "vat_treatment": "unknown", "vat_account": "2641", "occurrence_count": 1}, WITHOUT_MOMS)
    assert outcome is None
    assert after == before

  @HEAD
  async def test_a_booking_at_another_rate_does_not_switch_off_a_template_since_corrected_to_it(self, session: AsyncSession) -> None:
    at25 = [
      {"account_number": "5420", "debit_amount": 80, "credit_amount": 0},
      {"account_number": "2641", "debit_amount": 20, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 100},
    ]
    outcome, before, after = await unlearn(session, {**SAAS_PAIR, "vat_treatment": "reduced_12", "vat_account": "2641", "occurrence_count": 1}, at25)
    assert outcome is None
    assert after == before

  @HEAD
  async def test_a_booking_with_the_templates_own_moms_of_no_one_rate_takes_its_occurrence_back(self, session: AsyncSession) -> None:
    mixed = [
      {"account_number": "5420", "debit_amount": 600, "credit_amount": 0},
      {"account_number": "2641", "debit_amount": 125, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 725},
    ]
    outcome, _, _ = await unlearn(session, {**SAAS_PAIR, "vat_treatment": "unknown", "vat_account": "2641", "occurrence_count": 3}, mixed)
    assert outcome == "decremented"

  @HEAD
  async def test_moms_lines_that_take_part_of_each_other_back_are_read_net(self, session: AsyncSession) -> None:
    """A 25 % booking with an inline correction is still 25 %."""
    corrected = [
      {"account_number": "5420", "debit_amount": 580, "credit_amount": 0},
      {"account_number": "2641", "debit_amount": 170, "credit_amount": 0},
      {"account_number": "2641", "debit_amount": 0, "credit_amount": 25},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 725},
    ]
    outcome, _, _ = await unlearn(session, {**SAAS_PAIR, "vat_treatment": "standard_25", "vat_account": "2641", "occurrence_count": 3}, corrected)
    assert outcome == "decremented"

  @HEAD
  async def test_the_pairs_own_accounts_are_not_read_as_moms_a_template_booked_on_a_moms_account_is_still_unlearned(self, session: AsyncSession) -> None:
    lines = [{"account_number": "2641", "debit_amount": 100, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 100}]
    held = {"debit_account": "2641", "credit_account": "1930", "vat_treatment": None, "vat_account": None, "occurrence_count": 2}
    outcome, _, _ = await unlearn(session, held, lines)
    assert outcome == "decremented"
