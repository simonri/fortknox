"""lib/bookkeeping/__tests__/mapping-engine.test.ts: saveUserMappingRule and evaluateMappingRules (rule matching on the
working title and the bank's original text, defaults, private and capitalized accounts, VAT lines on the SEK value,
SEK thresholds and bands on foreign transactions, VAT registration).

The rules are rows of the database for the seeded company; booking-templates and counterparty-templates are replaced
as the TS mocked them (no static or learned template matches unless a case says so).
"""

from decimal import Decimal as D
from typing import Any

import pytest
from api.bookkeeping import booking_templates, counterparty_templates
from api.bookkeeping.mapping_engine import evaluate_mapping_rules, save_user_mapping_rule
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs, fake_vat_treatment_stubs
from api.tests.bookkeeping.mapping_fakes import insert_rule, make_transaction
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

GENERIC_BANK_TEXTS = ["INSÄTTNING", "KORTKÖP", "ÖVERFÖRING", "BG-BETALNING", "Insättning 4455-1234", "Överföring via internet"]


class Templates:
  def __init__(self) -> None:
    self.matches: list[Any] = []
    self.built: Any = None
    self.build_calls: list[tuple[Any, ...]] = []


@pytest.fixture
def templates(monkeypatch: pytest.MonkeyPatch) -> Templates:
  fake_currency_owner_stubs(monkeypatch)
  fake_vat_treatment_stubs(monkeypatch)
  state = Templates()

  async def find_counterparty_template(*_: Any) -> None:
    return None

  def find_matching_templates(*_: Any) -> list[Any]:
    return state.matches

  def build_mapping_result_from_template(*args: Any) -> Any:
    state.build_calls.append(args)
    return state.built

  monkeypatch.setattr(counterparty_templates, "find_counterparty_template", find_counterparty_template)
  monkeypatch.setattr(booking_templates, "find_matching_templates", find_matching_templates)
  monkeypatch.setattr(booking_templates, "build_mapping_result_from_template", build_mapping_result_from_template)
  return state


async def rules_of(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  result = await session.execute(text("SELECT * FROM mapping_rules WHERE company_id = :c ORDER BY priority, rule_name"), {"c": s.company_id})
  return [dict(row) for row in result.mappings()]


async def evaluate(session: AsyncSession, s: Seeded, tx: dict[str, Any], entity_type: str = "enskild_firma", *args: Any) -> Any:
  return await evaluate_mapping_rules(session, s.company_id, tx, entity_type, *args)


# ── saveUserMappingRule ──────────────────────────────────────────────────────────────────────────────────────────


class TestSaveUserMappingRule:
  async def test_saves_an_auto_learned_rule_without_user_description(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await save_user_mapping_rule(session, s.company_id, "ICA Maxi", "5410", "1930", False)
    [rule] = await rules_of(session, s)
    assert (rule["rule_name"], rule["rule_type"], rule["priority"], rule["merchant_pattern"]) == ("Learned: ICA Maxi", "merchant_name", 10, "ICA Maxi")
    assert (rule["debit_account"], rule["credit_account"], rule["risk_level"], rule["confidence_score"], rule["source"]) == (
      "5410",
      "1930",
      "NONE",
      D("0.95"),
      "auto",
    )
    assert rule["default_private"] is False and rule["requires_review"] is False

  async def test_saves_a_user_described_rule_with_priority_5_and_confidence_098(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await save_user_mapping_rule(session, s.company_id, "Restaurant XYZ", "6071", "1930", False, "an earlier description")
    await save_user_mapping_rule(session, s.company_id, "Restaurant XYZ", "6071", "1930", False, "business lunch with client", "restaurant_dining")
    [rule] = await rules_of(session, s)  # the latest description replaced the earlier one
    assert (rule["rule_name"], rule["priority"], rule["confidence_score"], rule["source"]) == ("Described: Restaurant XYZ", 5, D("0.98"), "user_description")
    assert (rule["user_description"], rule["template_id"]) == ("business lunch with client", "restaurant_dining")

  async def test_does_not_throw_on_insert_error(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await session.execute(text("CREATE FUNCTION pg_temp.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'DB error'; END $$"))
    await session.execute(text("CREATE TRIGGER refuse_insert BEFORE INSERT ON mapping_rules FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse()"))
    assert await save_user_mapping_rule(session, s.company_id, "ICA Maxi", "5410", "1930", False) is None
    await session.execute(text("DROP TRIGGER refuse_insert ON mapping_rules"))
    assert await rules_of(session, s) == []  # the transaction is still usable

  async def test_escapes_special_regex_characters_in_the_merchant_name(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await save_user_mapping_rule(session, s.company_id, "Test (Pty) Ltd.", "5410", "1930", False)
    [rule] = await rules_of(session, s)
    assert rule["merchant_pattern"] == r"Test \(Pty\) Ltd\."

  # A text that only says how the money moved names no one: the next row with it is someone else, so no rule is learned
  # from it (crm#1707).
  @pytest.mark.parametrize("merchant", GENERIC_BANK_TEXTS)
  async def test_saves_no_rule_for_the_generic_bank_text(self, session: AsyncSession, templates: Templates, merchant: str) -> None:
    s = await seed_company(session)
    await save_user_mapping_rule(session, s.company_id, merchant, "1930", "2081", False)
    assert await rules_of(session, s) == []

  async def test_saves_no_described_rule_for_a_generic_bank_text_either(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await save_user_mapping_rule(session, s.company_id, "INSÄTTNING", "1930", "2081", False, "aktiekapital", "share_capital_deposit")
    assert await rules_of(session, s) == []

  @pytest.mark.parametrize("merchant", ["KORTKÖP 260612 ICA MAXI", "Överföring Telia", "INSÄTTNING STRIPE"])
  async def test_still_saves_a_rule_for_the_mixed_text_which_names_a_counterparty(self, session: AsyncSession, templates: Templates, merchant: str) -> None:
    s = await seed_company(session)
    await save_user_mapping_rule(session, s.company_id, merchant, "5410", "1930", False)
    assert len(await rules_of(session, s)) == 1


# ── evaluateMappingRules ─────────────────────────────────────────────────────────────────────────────────────────


class TestEvaluateMappingRules:
  async def test_matches_a_description_pattern_only_in_original_description(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    tx = make_transaction(amount=-100, merchant_name=None, description="Vercel Jul", original_description="Vercel Jul Överföring via internet")
    await insert_rule(session, s.company_id, description_pattern="Överföring via internet")
    assert (await evaluate(session, s, tx))["debit_account"] == "6540"

  async def test_matches_a_merchant_pattern_only_in_original_description(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    tx = make_transaction(amount=-100, merchant_name=None, description="SPOTIFY AB", original_description="SPOTIFY AB Kortköp")
    await insert_rule(session, s.company_id, rule_type="merchant_name", merchant_pattern="SPOTIFY AB Kortköp")
    assert (await evaluate(session, s, tx))["debit_account"] == "6540"

  # A stored rule learned from a generic bank text (crm#1707): what saveUserMappingRule wrote before it refused generic
  # texts. The first deposit was share capital, so every later "INSÄTTNING" (a card payout, a customer payment) was
  # offered 2081.
  async def _learned(self, session: AsyncSession, s: Seeded, merchant_pattern: str) -> None:
    await insert_rule(
      session,
      s.company_id,
      rule_name=f"Learned: {merchant_pattern}",
      rule_type="merchant_name",
      priority=10,
      merchant_pattern=merchant_pattern,
      debit_account="1930",
      credit_account="2081",
      risk_level="NONE",
      confidence_score=0.95,
      source="auto",
    )

  @pytest.mark.parametrize(
    ("pattern", "merchant", "description"),
    [
      ("INSÄTTNING", "INSÄTTNING", "STRIPE Shopi"),
      ("KORTKÖP", "KORTKÖP", "KORTKÖP 1234"),
      ("ÖVERFÖRING", "ÖVERFÖRING", "Överföring 5541"),
      ("BG-BETALNING", "BG-BETALNING", "BG-BETALNING 5050-1055"),
    ],
  )
  async def test_a_generic_learned_rule_no_longer_applies_to_an_unrelated_row(
    self, session: AsyncSession, templates: Templates, pattern: str, merchant: str, description: str
  ) -> None:
    s = await seed_company(session)
    await self._learned(session, s, pattern)
    tx = make_transaction(amount=14000, merchant_name=merchant, description=description, original_description=description)
    result = await evaluate(session, s, tx, "aktiebolag")
    assert result["rule"] is None
    assert result["credit_account"] != "2081"

  async def test_a_rule_on_a_real_merchant_still_applies(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    rule_id = await insert_rule(session, s.company_id, rule_type="merchant_name", merchant_pattern="ICA Maxi", source="auto")
    result = await evaluate(session, s, make_transaction(amount=-100, merchant_name="ICA Maxi", description="ICA Maxi"), "aktiebolag")
    assert (str(result["rule"]["id"]), result["debit_account"]) == (str(rule_id), "6540")

  async def test_a_rule_on_a_mixed_text_still_applies_escaped_as_stored(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    rule_id = await insert_rule(session, s.company_id, rule_type="merchant_name", merchant_pattern=r"KORTKÖP ICA \(MAXI\)", source="auto")
    tx = make_transaction(amount=-100, merchant_name="KORTKÖP ICA (MAXI)", description="KORTKÖP ICA (MAXI)")
    result = await evaluate(session, s, tx, "aktiebolag")
    assert (str(result["rule"]["id"]), result["debit_account"]) == (str(rule_id), "6540")

  async def test_invalid_regex_substring_fallback_also_scans_original_description(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    tx = make_transaction(
      amount=-100, merchant_name=None, description="Stripe: Billing - Usage Fee", original_description="Stripe: Billing - Usage Fee (2026-07-26)"
    )
    await insert_rule(session, s.company_id, description_pattern="fee (2026")
    assert (await evaluate(session, s, tx))["debit_account"] == "6540"

  async def test_does_not_match_when_the_pattern_is_in_neither_text(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    tx = make_transaction(amount=-100, merchant_name=None, description="Vercel Jul", original_description="Vercel Jul Överföring via internet")
    await insert_rule(session, s.company_id, description_pattern="Kortköp")
    assert (await evaluate(session, s, tx))["debit_account"] == "6991"

  async def test_returns_the_default_result_when_no_rules_match_expense(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    result = await evaluate(session, s, make_transaction(amount=-100, merchant_name="Unknown"))
    assert (result["debit_account"], result["credit_account"], result["confidence"], result["requires_review"]) == ("6991", "1930", D("0.1"), True)

  async def test_returns_vat_neutral_3900_as_the_default_income_account(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    result = await evaluate(session, s, make_transaction(amount=500, merchant_name="Unknown"))
    assert (result["debit_account"], result["credit_account"], result["requires_review"]) == ("1930", "3900", True)

  async def _private_rule(self, session: AsyncSession, s: Seeded) -> None:
    await insert_rule(
      session,
      s.company_id,
      rule_name="Private fallback",
      rule_type="merchant_name",
      merchant_pattern="Private",
      debit_account=None,
      credit_account=None,
      default_private=True,
      confidence_score=0.8,
    )

  async def test_uses_2893_for_default_private_with_aktiebolag(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._private_rule(session, s)
    result = await evaluate(session, s, make_transaction(amount=-500, merchant_name="Private Purchase"), "aktiebolag")
    assert result["debit_account"] == "2893" and result["default_private"] is True

  async def test_uses_2013_for_default_private_with_enskild_firma(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._private_rule(session, s)
    result = await evaluate(session, s, make_transaction(amount=-500, merchant_name="Private Purchase"))
    assert result["debit_account"] == "2013"

  async def _equipment_rule(self, session: AsyncSession, s: Seeded, **overrides: Any) -> None:
    await insert_rule(
      session,
      s.company_id,
      **{
        "rule_name": "Equipment",
        "rule_type": "merchant_name",
        "priority": 50,
        "merchant_pattern": "Equipment",
        "debit_account": "5410",
        "capitalized_debit_account": "1250",
        **overrides,
      },
    )

  async def test_applies_the_year_based_capitalization_threshold(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._equipment_rule(session, s)
    result = await evaluate(session, s, make_transaction(amount=-30000, date="2024-06-15", merchant_name="Equipment Store"))
    assert result["debit_account"] == "1250"

  async def test_uses_the_2025_threshold_for_2025_transactions(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._equipment_rule(session, s)
    result = await evaluate(session, s, make_transaction(amount=-29000, date="2025-03-15", merchant_name="Equipment Store"))
    assert result["debit_account"] == "5410"

  async def test_matches_a_merchant_pattern_rule(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await insert_rule(
      session,
      s.company_id,
      rule_name="Learned: ICA Maxi",
      rule_type="merchant_name",
      priority=10,
      merchant_pattern="ICA Maxi",
      debit_account="5410",
      risk_level="NONE",
      confidence_score=0.95,
      source="auto",
    )
    result = await evaluate(session, s, make_transaction(amount=-299, merchant_name="ICA Maxi", description="ICA MAXI STOCKHOLM"))
    assert (result["debit_account"], result["credit_account"], result["confidence"]) == ("5410", "1930", D("0.95"))

  async def _rc_rule(self, session: AsyncSession, s: Seeded, debit_account: str = "5421") -> None:
    await insert_rule(
      session,
      s.company_id,
      rule_name="AWS reverse charge",
      rule_type="merchant_name",
      priority=10,
      merchant_pattern="AWS",
      debit_account=debit_account,
      vat_treatment="reverse_charge",
    )

  async def test_emits_both_fiktiv_moms_and_basbelopp_lines_for_reverse_charge_rules(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rc_rule(session, s)
    vat = (await evaluate(session, s, make_transaction(amount=-1000, merchant_name="AWS", description="AWS EU-WEST-1")))["vat_lines"]
    assert len(vat) == 4
    assert (vat[0]["account_number"], vat[0]["debit_amount"]) == ("2645", 250)
    assert (vat[1]["account_number"], vat[1]["credit_amount"]) == ("2614", 250)
    assert (vat[2]["account_number"], vat[2]["debit_amount"]) == ("4535", 1000)
    assert (vat[3]["account_number"], vat[3]["credit_amount"]) == ("4598", 1000)

  async def test_skips_basbelopp_when_the_rule_already_debits_a_basis_account(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rc_rule(session, s, "4535")
    vat = (await evaluate(session, s, make_transaction(amount=-1000, merchant_name="AWS")))["vat_lines"]
    assert [line["account_number"] for line in vat] == ["2645", "2614"]

  # crm#1096: the rule's account decides with the company's momskoder, as every booking door settles it
  # (reconcileRcBasisWithChart). Ingestion and the inbox suggestion book or show what evaluateMappingRules returns.
  async def _rc_momskod_rule(self, session: AsyncSession, s: Seeded, debit_account: str) -> None:
    await insert_rule(
      session,
      s.company_id,
      rule_name="SaaS reverse charge",
      rule_type="merchant_name",
      priority=10,
      merchant_pattern="AWS",
      debit_account=debit_account,
      vat_treatment="reverse_charge",
      risk_level="LOW",
      confidence_score=0.9,
      # The TS fixture's source 'user' is no value mapping_rules_source_check allows; a person's rule is this one.
      source="user_description",
    )

  @staticmethod
  def _momskoder(account: str, treatment: str, rate: float | None = None) -> Any:
    calls: list[None] = []

    async def load_chart() -> dict[str, dict[str, Any]]:
      calls.append(None)
      return {account: {"default_vat_treatment": treatment, "default_vat_rate": rate}}

    load_chart.calls = calls  # type: ignore[attr-defined]
    return load_chart

  @staticmethod
  def _shape(lines: list[Any]) -> list[tuple[str, Any, Any]]:
    return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]

  async def test_rc_momskod_books_no_basis_pair_on_an_account_whose_momskod_reports_ruta_20_24(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rc_momskod_rule(session, s, "6540")
    load_chart = self._momskoder("6540", "reverse_charge_eu_services")
    result = await evaluate(session, s, make_transaction(amount=-1000, merchant_name="AWS"), "enskild_firma", None, None, load_chart)
    assert self._shape(result["vat_lines"]) == [("2645", 250, 0), ("2614", 0, 250)]
    assert len(load_chart.calls) == 1

  async def test_rc_momskod_self_assesses_at_the_momssats_of_the_account_12(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rc_momskod_rule(session, s, "4057")
    load_chart = self._momskoder("4057", "reverse_charge_eu_goods", 0.12)
    result = await evaluate(session, s, make_transaction(amount=-1000, merchant_name="AWS"), "enskild_firma", None, None, load_chart)
    assert self._shape(result["vat_lines"]) == [("2645", 120, 0), ("2624", 0, 120)]

  async def test_rc_momskod_keeps_the_pair_on_an_ordinary_account(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rc_momskod_rule(session, s, "6541")
    load_chart = self._momskoder("6540", "reverse_charge_eu_services")
    result = await evaluate(session, s, make_transaction(amount=-1000, merchant_name="AWS"), "enskild_firma", None, None, load_chart)
    assert [line["account_number"] for line in result["vat_lines"]] == ["2645", "2614", "4535", "4598"]

  async def test_derives_rule_input_vat_from_the_sek_value_for_a_foreign_transaction(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await insert_rule(
      session,
      s.company_id,
      rule_name="Adobe standard VAT",
      rule_type="merchant_name",
      priority=10,
      merchant_pattern="Adobe",
      debit_account="5420",
      vat_treatment="standard_25",
      vat_debit_account="2641",
    )
    tx = make_transaction(amount=-100, currency="EUR", exchange_rate=11, merchant_name="Adobe", description="ADOBE SYSTEMS")
    vat = (await evaluate(session, s, tx))["vat_lines"]
    assert len(vat) == 1
    assert (vat[0]["account_number"], vat[0]["debit_amount"]) == ("2641", 220)

  async def test_derives_reverse_charge_lines_from_the_sek_value_amount_sek_wins(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rc_rule(session, s)
    tx = make_transaction(amount=-100, currency="USD", amount_sek=-950, exchange_rate=10, merchant_name="AWS", description="AWS EU-WEST-1")
    vat = (await evaluate(session, s, tx))["vat_lines"]
    assert len(vat) == 4
    assert (vat[0]["account_number"], vat[0]["debit_amount"]) == ("2645", D("237.5"))
    assert (vat[1]["account_number"], vat[1]["credit_amount"]) == ("2614", D("237.5"))
    assert vat[2]["debit_amount"] == 950 and vat[3]["credit_amount"] == 950


# ── SEK thresholds on foreign-currency transactions ──────────────────────────────────────────────────────────────


class TestSekThresholdsOnForeignTransactions:
  async def _rule(self, session: AsyncSession, s: Seeded, **overrides: Any) -> None:
    await insert_rule(
      session,
      s.company_id,
      **{
        "rule_name": "Equipment",
        "rule_type": "merchant_name",
        "priority": 50,
        "merchant_pattern": "Equipment",
        "debit_account": "5410",
        "capitalized_debit_account": "1250",
        **overrides,
      },
    )

  def _tx(self, **overrides: Any) -> dict[str, Any]:
    return make_transaction(**{"date": "2026-06-15", "merchant_name": "Equipment Store", **overrides})

  async def test_capitalizes_a_sek_34500_laptop(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s)
    result = await evaluate(session, s, self._tx(amount=-34500, currency="SEK"))
    assert result["debit_account"] == "1250" and result["requires_review"] is False

  async def test_expenses_a_sek_20000_laptop(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s)
    result = await evaluate(session, s, self._tx(amount=-20000, currency="SEK"))
    assert result["debit_account"] == "5410" and result["requires_review"] is False

  # PBB 2027 is 59 600 kr (regeringen.se, 2026-09-24), so half is 29 800. Without a 2027 row the threshold fell back to
  # 2026's 29 600 and this purchase was capitalised although it is an inventarie av mindre värde.
  async def test_expenses_a_sek_29700_purchase_in_2027_under_the_2027_half_pbb(self, session: AsyncSession, templates: Templates) -> None:
    from api.bookkeeping import mapping_engine

    assert mapping_engine.get_capitalization_threshold(2027) == 29800
    s = await seed_company(session)
    await self._rule(session, s)
    result = await evaluate(session, s, self._tx(amount=-29700, currency="SEK", date="2027-01-15"))
    assert result["debit_account"] == "5410"

  async def test_capitalizes_a_3000_eur_laptop_with_an_exchange_rate(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s)
    result = await evaluate(session, s, self._tx(amount=-3000, currency="EUR", amount_sek=None, exchange_rate=11.5))
    assert result["debit_account"] == "1250" and result["requires_review"] is False

  async def test_capitalizes_a_3000_eur_laptop_with_amount_sek(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s)
    result = await evaluate(session, s, self._tx(amount=-3000, currency="EUR", amount_sek=-34500, exchange_rate=None))
    assert result["debit_account"] == "1250"

  async def test_declines_to_auto_classify_a_3000_eur_laptop_with_no_rate(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s)
    result = await evaluate(session, s, self._tx(amount=-3000, currency="EUR", amount_sek=None, exchange_rate=None))
    assert result["requires_review"] is True
    assert result["confidence"] < D("0.8")
    assert "växelkurs saknas" in result["description"]

  async def test_leaves_rules_that_cannot_capitalize_untouched_without_a_rate(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s, capitalized_debit_account=None)
    result = await evaluate(session, s, self._tx(amount=-3000, currency="EUR", amount_sek=None, exchange_rate=None))
    assert (result["debit_account"], result["requires_review"], result["confidence"]) == ("5410", False, D("0.9"))

  async def test_evaluates_a_user_amount_band_against_sek(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s, rule_name="Small equipment", amount_max=5000, capitalized_debit_account=None)
    result = await evaluate(session, s, self._tx(amount=-3000, currency="EUR", amount_sek=None, exchange_rate=11.5))
    assert result["rule"] is None and result["debit_account"] == "6991" and result["requires_review"] is True

  async def test_matches_a_user_amount_band_when_the_sek_value_is_inside(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s, rule_name="Small equipment", amount_min=1000, amount_max=5000, capitalized_debit_account=None)
    result = await evaluate(session, s, self._tx(amount=-100, currency="EUR", amount_sek=None, exchange_rate=11.5))
    assert (result["debit_account"], result["confidence"]) == ("5410", D("0.9"))

  async def test_skips_an_amount_band_rule_when_the_transaction_has_no_sek_value(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s, rule_name="Small equipment", amount_max=5000, capitalized_debit_account=None)
    result = await evaluate(session, s, self._tx(amount=-3000, currency="EUR", amount_sek=None, exchange_rate=None))
    assert result["rule"] is None and result["requires_review"] is True

  async def test_still_applies_sek_amount_bands_for_sek_transactions(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s, rule_name="Small equipment", amount_min=1000, amount_max=5000, capitalized_debit_account=None)
    result = await evaluate(session, s, self._tx(amount=-3000, currency="SEK"))
    assert result["debit_account"] == "5410"

  async def test_vat_registration_books_a_matched_25_rule_gross_when_not_registered(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    await self._rule(session, s, merchant_pattern="Adobe", vat_treatment="standard_25")
    tx = make_transaction(amount=-1250, merchant_name="Adobe", description="Adobe")
    registered = await evaluate(session, s, tx)
    assert [(line["account_number"], line["debit_amount"]) for line in registered["vat_lines"]] == [("2641", 250)]
    assert await evaluate(session, s, tx, "enskild_firma", None, True) == registered
    not_registered = await evaluate(session, s, tx, "enskild_firma", None, False)
    assert not_registered["debit_account"] == "5410"
    assert not_registered["vat_lines"] == []

  async def test_vat_registration_hands_the_flag_to_the_static_template_builder(self, session: AsyncSession, templates: Templates) -> None:
    s = await seed_company(session)
    template = {"id": "it_saas_subscription"}
    templates.matches = [{"template": template, "confidence": D("0.9")}]
    templates.built = {
      "rule": None,
      "template_id": "it_saas_subscription",
      "debit_account": "5420",
      "credit_account": "1930",
      "risk_level": "NONE",
      "confidence": D(1),
      "requires_review": False,
      "default_private": False,
      "vat_lines": [],
      "description": "stub",
    }
    tx = make_transaction(amount=-100, merchant_name="Nomatch")
    await evaluate(session, s, tx, "enskild_firma", None, False)
    # No skattekonto account: the template names no 1630.
    assert templates.build_calls == [(template, tx, "enskild_firma", False, None)]


class TestATemplateOnABasisAccount:
  """Not a TS case: a matched catalog template on a BAS basis account is settled like a rule's result."""

  @pytest.mark.parametrize(("template_id", "pair"), [("goods_purchase_eu", []), ("it_saas_non_eu", ["4531", "4598"])])
  async def test_reports_the_purchase_in_its_ruta_once(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, template_id: str, pair: list[str]) -> None:
    fake_currency_owner_stubs(monkeypatch)
    s = await seed_company(session)
    template = booking_templates.get_template_by_id(template_id)
    assert template is not None
    monkeypatch.setattr(booking_templates, "find_matching_templates", lambda *_args, **_kwargs: [{"template": template, "confidence": 0.9}])
    result = await evaluate_mapping_rules(session, s.company_id, make_transaction(amount=-1000), "aktiebolag")
    assert result["debit_account"] == template["debit_account"]
    accounts = sorted(str(line["account_number"]) for line in result["vat_lines"])
    assert accounts == sorted(["2614", "2645", *pair])


class TestTheBankLegOfACardLedger:
  """Not a TS case here (load-card-ledgers.ts is banking's): a rule learned on a card row still carries the card's 2890
  as its bank leg, and a bank row settles it on its own ledger only when 2890 is one of the company's cards."""

  @pytest.mark.parametrize(("has_card", "credit"), [(True, "1932"), (False, "2890")])
  async def test_settles_on_the_row_s_ledger_when_the_company_has_the_card(
    self, session: AsyncSession, templates: Templates, has_card: bool, credit: str
  ) -> None:
    s = await seed_company(session)
    if has_card:
      await session.execute(
        text(
          """
          INSERT INTO cash_accounts (company_id, name, currency, ledger_account, kind, source, is_primary)
          VALUES (:c, 'Kort', 'SEK', '2890', 'card', 'manual', false)
        """
        ),
        {"c": s.company_id},
      )
    await insert_rule(session, s.company_id, merchant_pattern="Figma", debit_account="6540", credit_account="2890")
    result = await evaluate(session, s, make_transaction(amount=-349, merchant_name="Figma"), "enskild_firma", "1932")
    assert (result["debit_account"], result["credit_account"]) == ("6540", credit)


class TestASkattekontoTemplate:
  """Not a TS case: "Insättning skattekonto" books 2012 for an enskild firma that runs its skattekonto there (PH 175),
  and no suggestion is made when the account cannot be read."""

  @staticmethod
  def _match_deposit(monkeypatch: pytest.MonkeyPatch) -> None:
    template = booking_templates.get_template_by_id("financial_tax_account")
    monkeypatch.setattr(booking_templates, "find_matching_templates", lambda *_args, **_kwargs: [{"template": template, "confidence": 0.9}])

  async def test_books_the_company_s_skattekonto_account(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, entity_type, skattekonto_account) VALUES (:c, 'enskild_firma', '2012')
        ON CONFLICT (company_id) DO UPDATE SET entity_type = EXCLUDED.entity_type, skattekonto_account = EXCLUDED.skattekonto_account
      """),
      {"c": s.company_id},
    )
    self._match_deposit(monkeypatch)
    result = await evaluate_mapping_rules(session, s.company_id, make_transaction(amount=-5000, merchant_name=None), "enskild_firma")
    assert (result["debit_account"], result["credit_account"]) == ("2012", "1930")

  async def test_suggests_nothing_when_the_account_cannot_be_read(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(*_: Any) -> str:
      raise RuntimeError("Kunde inte läsa skattekontots konto: timeout")

    s = await seed_company(session)
    self._match_deposit(monkeypatch)
    monkeypatch.setattr(booking_templates, "resolve_skattekonto_account", unreadable)
    result = await evaluate_mapping_rules(session, s.company_id, make_transaction(amount=-5000, merchant_name=None), "enskild_firma")
    assert (result["debit_account"], result["requires_review"]) == ("6991", True)
