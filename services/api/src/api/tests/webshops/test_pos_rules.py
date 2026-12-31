"""The pure rules of the point-of-sale sales: the daily takings voucher, the account settings and the business day (port of
src/lib/pos-sales/__tests__/{evaluate,settings,business-day}.test.ts)."""

import json
from datetime import UTC, datetime
from decimal import Decimal

from api.accounts.bas_reference import is_standard_bas_account
from api.common.zod import safe_parse
from api.tests.webshops.pos_day_model import pos_day, restaurant_day, tender, totals, vat_group
from api.webshop_orders.pos_business_day import dates_between, latest_closed_business_day, next_morning_run
from api.webshop_orders.pos_evaluate import PosDayEntry, PosDayEvaluation, build_pos_day_entry, evaluate_pos_day, pos_day_description
from api.webshop_orders.pos_settings import DEFAULT_POS_SALES_SETTINGS, PosSalesSettingsPatchSchema, apply_pos_sales_settings_patch, resolve_pos_sales_settings

DEFAULTS = DEFAULT_POS_SALES_SETTINGS


def sides(entry: PosDayEntry) -> list[tuple[str, Decimal, Decimal, str | None]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"], line.get("line_description")) for line in entry.lines]


def total(entry: PosDayEntry) -> tuple[Decimal, Decimal]:
  return sum((line["debit_amount"] for line in entry.lines), Decimal(0)), sum((line["credit_amount"] for line in entry.lines), Decimal(0))


class TestBuildPosDayEntry:
  def test_books_the_worked_example_with_the_default_mapping(self) -> None:
    entry = build_pos_day_entry(restaurant_day(), DEFAULTS)
    assert entry.problems == []
    assert sides(entry) == [
      ("1686", 28000, 0, "Kortbetalningar"),
      ("1686", 6000, 0, "Swish"),
      ("1910", 5070, 0, "Kontant"),
      ("3001", 0, 9000, "Försäljning 25 % moms"),
      ("2611", 0, 2250, "Utgående moms 25 %"),
      ("3002", 0, 22000, "Försäljning 12 % moms"),
      ("2621", 0, 2640, "Utgående moms 12 %"),
      ("3003", 0, 3000, "Försäljning 6 % moms"),
      ("2631", 0, 180, "Utgående moms 6 %"),
    ]
    assert total(entry) == (39070, 39070)
    assert entry.rounding_amount == 0

  def test_credits_tips_to_the_liability_account_inside_the_card_tender(self) -> None:
    entry = build_pos_day_entry(restaurant_day(tenders=[tender("card", 28640, tips=640), tender("swish", 6000), tender("cash", 5070)], tips=640), DEFAULTS)
    assert entry.problems == []
    assert ("2820", 0, 640, "Dricks att betala ut till personalen") in sides(entry)
    debit, credit = total(entry)
    assert debit == credit

  def test_books_a_small_difference_on_the_rounding_account_on_the_side_that_balances(self) -> None:
    short = build_pos_day_entry(restaurant_day(tenders=[tender("cash", 39069.6)]), DEFAULTS)
    assert short.problems == []
    assert short.rounding_amount == Decimal("-0.4")
    assert ("3740", Decimal("0.4"), 0, "Öres- och kronutjämning") in sides(short)

    over = build_pos_day_entry(restaurant_day(tenders=[tender("cash", 39070.5)]), DEFAULTS)
    assert over.rounding_amount == Decimal("0.5")
    assert ("3740", 0, Decimal("0.5"), "Öres- och kronutjämning") in sides(over)

  def test_refuses_a_difference_above_max_rounding_instead_of_hiding_it(self) -> None:
    entry = build_pos_day_entry(restaurant_day(tenders=[tender("cash", 39000)]), DEFAULTS)
    assert entry.lines == []
    assert entry.problems == [{"code": "not_balanced", "params": {"difference": -70}}]

  def test_stops_a_day_whose_tender_has_no_account_and_a_vat_free_sale_by_default(self) -> None:
    entry = build_pos_day_entry(
      pos_day(
        vatGroups=[vat_group(12, 22000, 2640), vat_group(0, 500, 0)],
        sales=totals(22500, 2640),
        tenders=[tender("card", 24640), tender("invoice", 500, method="faktura")],
      ),
      DEFAULTS,
    )
    assert entry.lines == []
    assert entry.problems == [
      {"code": "tender_unmapped", "params": {"kind": "invoice", "method": "faktura", "amount": 500}},
      {"code": "vat_rate_unmapped", "params": {"rate": 0, "gross": 500}},
    ]

  def test_books_vat_free_sales_once_a_person_chose_the_account(self) -> None:
    settings = apply_pos_sales_settings_patch(DEFAULTS, {"revenue_accounts": {"0": "2421"}})
    entry = build_pos_day_entry(pos_day(vatGroups=[vat_group(0, 500, 0)], sales=totals(500, 0), tenders=[tender("card", 500)]), settings)
    assert entry.problems == []
    assert sides(entry) == [("1686", 500, 0, "Kortbetalningar"), ("2421", 0, 500, "Försäljning utan moms")]

  def test_swaps_sides_for_a_day_with_more_refunds_than_sales(self) -> None:
    entry = build_pos_day_entry(pos_day(sales=totals(-100, -12), vatGroups=[vat_group(12, -100, -12)], tenders=[tender("card", -112)]), DEFAULTS)
    assert entry.problems == []
    assert sides(entry) == [("1686", 0, 112, "Kortbetalningar"), ("3002", 100, 0, "Försäljning 12 % moms"), ("2621", 12, 0, "Utgående moms 12 %")]

  def test_names_another_method_and_keeps_every_line_on_one_side(self) -> None:
    settings = apply_pos_sales_settings_patch(DEFAULTS, {"tender_accounts": {"other": "1689"}})
    entry = build_pos_day_entry(pos_day(tenders=[tender("other", 112, method="wechat")]), settings)
    assert sides(entry)[0] == ("1689", 112, 0, "Betalsätt wechat")
    assert all(line["debit_amount"] == 0 or line["credit_amount"] == 0 for line in entry.lines)


class TestEvaluatePosDay:
  def test_is_ready_when_the_voucher_balances_and_nothing_was_reported(self) -> None:
    assert evaluate_pos_day(restaurant_day(), DEFAULTS) == PosDayEvaluation(status="ready", reasons=[], acknowledgeable=False)

  def test_is_empty_for_a_day_without_sales_or_payments(self) -> None:
    assert evaluate_pos_day(pos_day(sales=totals(0, 0), vatGroups=[], tenders=[]), DEFAULTS).status == "empty"

  def test_needs_review_for_provider_issues_which_a_person_may_acknowledge(self) -> None:
    message = "Kvitto 1: samma dricks stod på varje rad och räknades en gång"
    result = evaluate_pos_day(restaurant_day(issues=[{"code": "tips_counted_once", "message": message}]), DEFAULTS)
    assert (result.status, result.acknowledgeable) == ("needs_review", True)
    assert result.reasons == [{"code": "provider_issue", "params": {"code": "tips_counted_once"}, "message": message}]

  def test_never_lets_an_acknowledgement_cover_a_missing_account(self) -> None:
    settings = apply_pos_sales_settings_patch(DEFAULTS, {"tender_accounts": {"card": None}})
    result = evaluate_pos_day(restaurant_day(issues=[{"code": "prepaid_present", "message": "x"}]), settings)
    assert (result.status, result.acknowledgeable) == ("needs_review", False)
    assert [reason["code"] for reason in result.reasons] == ["tender_unmapped", "provider_issue"]

  def test_names_two_identical_problems_once(self) -> None:
    day = restaurant_day(tenders=[tender("invoice", 100, method="Card"), tender("invoice", 100, method="Card")])
    assert len(build_pos_day_entry(day, DEFAULTS).problems) == 2
    reasons = evaluate_pos_day(day, DEFAULTS).reasons
    assert reasons == [{"code": "tender_unmapped", "params": {"kind": "invoice", "method": "Card", "amount": 100}}]

  def test_flags_payments_without_any_sales(self) -> None:
    result = evaluate_pos_day(pos_day(sales=totals(0, 0), vatGroups=[], tips=50, tenders=[tender("card", 50, tips=50)]), DEFAULTS)
    assert (result.status, result.acknowledgeable) == ("needs_review", False)
    assert result.reasons[0]["code"] == "payments_without_sales"

  def test_the_reasons_are_stored_as_json_numbers(self) -> None:
    result = evaluate_pos_day(restaurant_day(tenders=[tender("cash", 39000.25)]), DEFAULTS)
    assert json.dumps(result.reasons) == '[{"code": "not_balanced", "params": {"difference": -69.75}}]'

  def test_the_description_says_what_when_where_and_from_which_system(self) -> None:
    assert pos_day_description({"businessDate": "2026-09-30"}, "Restaurang Exempel", "Kassa AB") == "Dagskassa 2026-09-30 Restaurang Exempel (Kassa AB)"


class TestPosSalesSettings:
  def test_defaults_to_bas_accounts_that_exist_in_the_catalogue(self) -> None:
    assert safe_parse(PosSalesSettingsPatchSchema, {**DEFAULTS, "max_rounding": 1}).success
    named = [*DEFAULTS["tender_accounts"].values(), *DEFAULTS["revenue_accounts"].values(), *DEFAULTS["vat_accounts"].values()]
    named += [DEFAULTS["tips_account"], DEFAULTS["rounding_account"]]
    assert [account for account in named if account is not None and not is_standard_bas_account(account)] == []
    # Card and Swish clear on 1686, never straight to revenue or the bank.
    assert (DEFAULTS["tender_accounts"]["card"], DEFAULTS["tender_accounts"]["swish"]) == ("1686", "1686")
    # Only a person knows whether a VAT-free sale is a gift card or exempt.
    assert DEFAULTS["revenue_accounts"]["0"] is None

  def test_merges_a_stored_map_over_the_defaults_key_by_key(self) -> None:
    resolved = resolve_pos_sales_settings({"tender_accounts": {"swish": "1930"}, "tips_account": "2829"})
    assert resolved["tender_accounts"] == {**DEFAULTS["tender_accounts"], "swish": "1930"}
    assert resolved["tips_account"] == "2829"
    assert resolved["vat_accounts"] == DEFAULTS["vat_accounts"]

  def test_falls_back_to_the_default_for_a_stored_value_that_no_longer_validates(self) -> None:
    resolved = resolve_pos_sales_settings({"tender_accounts": {"card": 1686, "cash": "kassa"}, "rounding_account": "37", "max_rounding": 500})
    assert resolved == DEFAULTS
    assert resolve_pos_sales_settings(None) == DEFAULTS
    assert resolve_pos_sales_settings("junk") == DEFAULTS

  def test_keeps_a_stored_null_a_kind_a_person_wants_to_review_each_time(self) -> None:
    assert resolve_pos_sales_settings({"tender_accounts": {"card": None}})["tender_accounts"]["card"] is None

  def test_applies_a_patch_without_touching_what_it_leaves_out(self) -> None:
    patch = safe_parse(PosSalesSettingsPatchSchema, {"revenue_accounts": {"0": "2421"}, "tender_accounts": {"invoice": "1510"}, "max_rounding": 2}).data
    settings = apply_pos_sales_settings_patch(DEFAULTS, patch)
    assert settings["revenue_accounts"] == {**DEFAULTS["revenue_accounts"], "0": "2421"}
    assert settings["tender_accounts"] == {**DEFAULTS["tender_accounts"], "invoice": "1510"}
    assert settings["max_rounding"] == 2
    assert DEFAULTS["max_rounding"] == 1

  def test_refuses_an_unknown_key_a_wrong_account_or_an_unknown_tender_kind(self) -> None:
    def accepted(patch: object) -> bool:
      return safe_parse(PosSalesSettingsPatchSchema, patch).success

    assert not accepted({"tips_account": "28200"})
    assert not accepted({"auto_book": True})
    assert not accepted({"tender_accounts": {"bitcoin": "1686"}})
    assert accepted({"tender_accounts": {"card": None}})
    assert not accepted({"max_rounding": 11})


def at(instant: str) -> datetime:
  return datetime.fromisoformat(instant).astimezone(UTC)


class TestBusinessDay:
  def test_is_yesterday_from_06_swedish_time_the_day_before_before_that(self) -> None:
    assert latest_closed_business_day(at("2026-10-01T03:59:00Z")) == "2026-09-29"
    assert latest_closed_business_day(at("2026-10-01T04:00:00Z")) == "2026-09-30"

  def test_follows_the_swedish_clock_in_winter_time_too(self) -> None:
    assert latest_closed_business_day(at("2026-12-01T04:59:00Z")) == "2026-11-29"
    assert latest_closed_business_day(at("2026-12-01T05:00:00Z")) == "2026-11-30"

  def test_uses_the_swedish_date_just_after_midnight(self) -> None:
    assert latest_closed_business_day(at("2026-10-01T22:30:00Z")) == "2026-09-30"

  def test_next_run_is_0615_today_when_still_ahead_else_tomorrow(self) -> None:
    assert next_morning_run(at("2026-10-01T03:00:00Z")) == at("2026-10-01T04:15:00Z")
    assert next_morning_run(at("2026-10-01T04:15:00Z")) == at("2026-10-02T04:15:00Z")

  def test_next_run_crosses_the_switch_to_winter_time_on_the_right_instant(self) -> None:
    assert next_morning_run(at("2026-10-24T10:00:00Z")) == at("2026-10-25T05:15:00Z")

  def test_lists_every_date_inclusive_and_nothing_for_a_reversed_range(self) -> None:
    assert dates_between("2026-09-29", "2026-10-02") == ["2026-09-29", "2026-09-30", "2026-10-01", "2026-10-02"]
    assert dates_between("2026-10-02", "2026-09-29") == []
    assert dates_between("2026-01-01", "2026-12-31", 3) == ["2026-01-01", "2026-01-02", "2026-01-03"]
