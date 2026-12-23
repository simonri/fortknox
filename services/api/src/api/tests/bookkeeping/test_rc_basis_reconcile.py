"""Port of src/lib/bookkeeping/__tests__/rc-basis-reconcile.test.ts (crm#1096), ported early by bookkeeping.delta.21: one
rule for "does this cost line already report its own reverse-charge basis, and at which sats", the declaration's,
applied by every bank-categorization door on the account the cost line finally lands on. A cost account the company gave
a reverse-charge momskod (4056 as EU goods, 6540 as EU services) reports ruta 20-24 itself; a 45xx / 4598 pair on top of
it put the purchase in the declaration twice, and fiktiv moms at another sats than the account's broke the per-rate
identity the filing gate checks.

The first two cases are split: the settled lines run here, the momsdeklaration over the verifikat (rutorFromTotals,
runVatDeclarationChecks, withRcBasisGapFindings) waits for reports.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import chart_vat_treatments
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.chart_vat_treatments import chart_vat_treatments_loader, fetch_chart_vat_treatments
from api.bookkeeping.rc_basis_reconcile import reconcile_rc_basis_with_chart, reconcile_rc_basis_with_cost_lines
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.money import sum_ore
from api.reports import vat_declaration_checks, vat_filing_gate, vat_revenue_accounts
from api.reports.service import rutor_from_totals
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs, fake_vat_treatment_stubs
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.fixtures.pg import seed_company
from api.tests.ledger.conftest import insert_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)
  fake_vat_treatment_stubs(monkeypatch)


def purchase(amount: int = -1000) -> dict[str, Any]:
  return make_transaction(amount=amount, amount_sek=amount, currency="SEK", exchange_rate=1, description="SAAS EU")


def rc_category(cost_account: str, amount: int = -1000) -> dict[str, Any]:
  """What a category booking of a reverse-charge purchase carries before the door settles it."""
  result = build_mapping_result_from_category("expense_software", purchase(amount), True, "aktiebolag", "reverse_charge")
  return {**result, "debit_account": cost_account}


def domestic() -> dict[str, Any]:
  return dict(build_mapping_result_from_category("expense_software", purchase(), True, "aktiebolag", "standard_25"))


def accounts(result: Any) -> list[str]:
  return [line["account_number"] for line in result["vat_lines"]]


def shape(result: Any) -> list[tuple[str, Any, Any]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in result["vat_lines"] if not line.get("business_line")]


def chart_of(codes: dict[str, str | tuple[str, float]]) -> dict[str, dict[str, Any]]:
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


def line(account: str, debit: int, credit: int, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "description": "", **extra}


def assert_balances(result: Any) -> None:
  lines = build_transaction_entry_lines(purchase(), result)
  assert sum_ore(entry["debit_amount"] for entry in lines) == sum_ore(entry["credit_amount"] for entry in lines)


def pattern() -> dict[str, Any]:
  return {
    **rc_category("5420"),
    "all_lines_complete": True,
    "vat_lines": [
      line("5420", 600, 0, business_line=True),
      line("6540", 400, 0, business_line=True),
      line("2645", 250, 0),
      line("2614", 0, 250),
      line("4535", 1000, 0),
      line("4599", 0, 1000),
    ],
  }


DECLARATION = "api.reports.vat_revenue_accounts.fetch_dynamic_vat_accounts"


async def declare(session: AsyncSession, result: Any, codes: dict[str, str | tuple[str, float]]) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
  """The momsdeklaration and its filing gate over one verifikat, with the chart read by the declaration's own loader: the
  rutor, the aggregate checks, and the per-rate evidence the per-verifikat finding is tiered by."""
  totals: dict[str, dict[str, Decimal]] = {}
  for entry in build_transaction_entry_lines(purchase(), result):
    total = totals.setdefault(entry["account_number"], {"debit": Decimal(0), "credit": Decimal(0)})
    total["debit"] += entry["debit_amount"]
    total["credit"] += entry["credit_amount"]
  s = await seed_company(session)
  for account, row in chart_of(codes).items():
    rate, treatment = row["default_vat_rate"], row["default_vat_treatment"]
    await insert_account(session, s.company_id, s.user_id, account, default_vat_rate=rate, default_vat_treatment=treatment)
  dynamic = await vat_revenue_accounts.fetch_dynamic_vat_accounts(session, s.company_id)
  rutor = rutor_from_totals(totals, dynamic)
  return rutor, vat_declaration_checks.run_vat_declaration_checks(rutor, totals), vat_filing_gate.rc_basis_totals_by_rate(totals, dynamic)


def gated(checks: list[dict[str, Any]], rutor: dict[str, Any], by_rate: dict[str, Any]) -> list[tuple[str, str]]:
  findings = vat_filing_gate.with_rc_basis_gap_findings(checks, {"status": "scanned", "gapCount": 1}, {"rutor": rutor, "rcBasisByRate": by_rate})
  return [(finding["code"], finding["status"]) for finding in findings]


class TestReconcileRcBasisWithCostLines:
  def test_drops_the_pair_on_a_cost_account_whose_momskod_reports_ruta_20_24(self) -> None:
    before = rc_category("4056")
    assert accounts(before) == ["2645", "2614", "4535", "4598"]
    assert accounts(reconcile_rc_basis_with_cost_lines(before, chart_of({"4056": "reverse_charge_eu_goods"}))) == ["2645", "2614"]

  def test_self_assesses_a_purchase_on_an_account_whose_momssats_is_12_at_12(self) -> None:
    after = reconcile_rc_basis_with_cost_lines(rc_category("6540"), chart_of({"6540": ("reverse_charge_eu_services", 0.12)}))
    assert shape(after) == [("2645", 120, 0), ("2624", 0, 120)]
    assert_balances(after)

  @pytest.mark.asyncio
  @pytest.mark.needs_stub(DECLARATION)
  async def test_the_declaration_counts_the_purchase_once(self, session: AsyncSession) -> None:
    codes: dict[str, str | tuple[str, float]] = {"4056": "reverse_charge_eu_goods"}
    before = rc_category("4056")
    # Without the settlement the basis lands twice: ruta 20 from 4056 and ruta 21 from 4535, against ruta 30 for one
    # purchase.
    rutor, checks, _ = await declare(session, before, codes)
    assert rutor["ruta20"] + rutor["ruta21"] == 2000
    assert [check["code"] for check in checks] == ["RC_OUTPUT_MISSING"]

    rutor, checks, by_rate = await declare(session, reconcile_rc_basis_with_cost_lines(before, chart_of(codes)), codes)
    assert [rutor[box] for box in ("ruta20", "ruta21", "ruta30", "ruta48")] == [1000, 0, 250, 250]
    assert checks == []
    assert by_rate == {"r25": 1000, "r12": 0, "r6": 0}

  @pytest.mark.asyncio
  @pytest.mark.needs_stub(DECLARATION)
  async def test_the_declaration_buckets_the_basis_at_the_accounts_momssats(self, session: AsyncSession) -> None:
    codes: dict[str, str | tuple[str, float]] = {"6540": ("reverse_charge_eu_services", 0.12)}
    rutor, checks, by_rate = await declare(session, reconcile_rc_basis_with_cost_lines(rc_category("6540"), chart_of(codes)), codes)
    assert [rutor[box] for box in ("ruta21", "ruta30", "ruta31", "ruta48")] == [1000, 0, 120, 120]
    assert checks == []
    # The per-rate identity holds (basbelopp = moms / sats at each sats), so even a per-verifikat finding could only be
    # advisory: nothing blocks.
    assert by_rate == {"r25": 0, "r12": 1000, "r6": 0}
    assert gated(checks, rutor, by_rate) == [("RC_BASIS_MISSING", "WARNING")]

    # Settled at 25 % instead, the basis is bucketed at 12 % with no fiktiv moms there: the identity breaks and the
    # per-verifikat finding blocks.
    at_25 = reconcile_rc_basis_with_cost_lines(rc_category("6540"), chart_of({"6540": "reverse_charge_eu_services"}))
    rutor, checks, by_rate = await declare(session, at_25, codes)
    assert by_rate == {"r25": 0, "r12": 1000, "r6": 0}
    assert gated(checks, rutor, by_rate) == [("RC_BASIS_MISSING", "ERROR")]

  def test_keeps_the_pair_as_the_same_object_on_an_ordinary_cost_account_and_on_one_whose_momssats_is_0(self) -> None:
    before = rc_category("6540")
    assert reconcile_rc_basis_with_cost_lines(before, {}) is before
    assert reconcile_rc_basis_with_cost_lines(before, chart_vat_treatments_of([{"account_number": "6540"}])) is before
    at_zero = rc_category("4538")
    assert reconcile_rc_basis_with_cost_lines(at_zero, chart_of({"4538": ("reverse_charge_eu_services", 0)})) is at_zero

  def test_drops_the_pair_on_an_unconfigured_bas_basis_account(self) -> None:
    assert accounts(reconcile_rc_basis_with_cost_lines(rc_category("4535"), {})) == ["2645", "2614"]
    assert shape(reconcile_rc_basis_with_cost_lines(rc_category("4536"), {})) == [("2645", 120, 0), ("2624", 0, 120)]

  def test_leaves_a_result_without_a_basis_pair_alone(self) -> None:
    result = domestic()
    assert reconcile_rc_basis_with_cost_lines(result, chart_of({"5420": "reverse_charge_eu_services"})) is result

  def test_decides_a_mirrored_refund_on_its_credit_account_where_the_cost_line_sits(self) -> None:
    refund = {
      **rc_category("1930"),
      "credit_account": "6540",
      "vat_lines": [line("2645", 0, 250), line("2614", 250, 0), line("4535", 0, 1000), line("4598", 1000, 0)],
    }
    assert accounts(reconcile_rc_basis_with_cost_lines(refund, chart_of({"6540": "reverse_charge_eu_services"}))) == ["2645", "2614"]
    at_6 = chart_of({"6540": ("reverse_charge_eu_services", 0.06)})
    assert shape(reconcile_rc_basis_with_cost_lines(refund, at_6)) == [("2645", 0, 60), ("2634", 60, 0)]
    assert reconcile_rc_basis_with_cost_lines(refund, {}) is refund

  def test_shrinks_a_learned_pattern_pair_by_the_cost_lines_that_report_the_basis_themselves(self) -> None:
    shrunk = reconcile_rc_basis_with_cost_lines(pattern(), chart_of({"6540": "reverse_charge_eu_services"}))
    assert shape(shrunk) == [("2645", 250, 0), ("2614", 0, 250), ("4535", 600, 0), ("4599", 0, 600)]
    assert_balances(shrunk)
    everything = reconcile_rc_basis_with_cost_lines(pattern(), chart_of({"5420": "reverse_charge_eu_services", "6540": "reverse_charge_eu_services"}))
    assert accounts(everything) == ["5420", "6540", "2645", "2614"]

  def test_re_rates_the_share_of_a_learned_pattern_on_an_account_at_another_momssats_and_keeps_the_pair_for_the_rest(self) -> None:
    settled = reconcile_rc_basis_with_cost_lines(pattern(), chart_of({"6540": ("reverse_charge_eu_services", 0.12)}))
    assert shape(settled) == [("2645", 150, 0), ("2614", 0, 150), ("4535", 600, 0), ("4599", 0, 600), ("2645", 48, 0), ("2624", 0, 48)]

  @pytest.mark.parametrize(
    ("result", "chart"),
    [
      (pattern, {"6540": "reverse_charge_eu_services"}),
      (pattern, {"6540": ("reverse_charge_eu_services", 0.12)}),
      (lambda: rc_category("4057"), {"4057": ("reverse_charge_eu_goods", 0.12)}),
    ],
    ids=["shrunk", "re-rated", "single"],
  )
  def test_changes_nothing_when_a_settled_result_is_settled_again(self, result: Any, chart: dict[str, Any]) -> None:
    before = result()
    once = reconcile_rc_basis_with_cost_lines(before, chart_of(chart))
    assert once is not before
    assert reconcile_rc_basis_with_cost_lines(once, chart_of(chart)) is once

  def test_leaves_anything_but_exactly_one_set_as_the_builders_book_it_as_it_is(self) -> None:
    chart = chart_of({"6540": "reverse_charge_eu_services"})
    one = rc_category("6540")
    two_pairs = {**one, "vat_lines": [*one["vat_lines"], line("4531", 1000, 0), line("4598", 0, 1000)]}
    assert reconcile_rc_basis_with_cost_lines(two_pairs, chart) is two_pairs
    # Fiktiv moms on another amount than the pair's is not a builder's set.
    moms = {"2645": line("2645", 200, 0), "2614": line("2614", 0, 200)}
    hand_built = {**one, "vat_lines": [moms.get(entry["account_number"], entry) for entry in one["vat_lines"]]}
    assert reconcile_rc_basis_with_cost_lines(hand_built, chart) is hand_built


class _LoadChart:
  def __init__(self, chart: dict[str, dict[str, Any]]) -> None:
    self.chart, self.calls = chart, 0

  async def __call__(self) -> dict[str, dict[str, Any]]:
    self.calls += 1
    return self.chart


@pytest.mark.asyncio
class TestReconcileRcBasisWithChart:
  async def test_reads_no_chart_for_a_result_without_a_basis_pair(self) -> None:
    load_chart, result = _LoadChart({}), domestic()
    assert await reconcile_rc_basis_with_chart(result, load_chart) is result
    assert load_chart.calls == 0

  async def test_settles_a_pair_with_the_chart_it_loads(self) -> None:
    load_chart = _LoadChart(chart_of({"4056": "reverse_charge_eu_goods"}))
    assert accounts(await reconcile_rc_basis_with_chart(rc_category("4056"), load_chart)) == ["2645", "2614"]
    assert load_chart.calls == 1


@pytest.mark.asyncio
class TestFetchChartVatTreatmentsAndLoader:
  async def test_reads_the_configured_momskoder_and_momssatser_of_class_4_6_accounts_for_the_company(self, session: AsyncSession) -> None:
    s, other = await seed_company(session), await seed_company(session)
    for company, account, treatment, rate in (
      (s, "4057", "reverse_charge_eu_goods", 0.12),
      (s, "5420", None, None),
      (s, "3308", "reverse_charge_eu_services", 0),
      (other, "4058", "reverse_charge_eu_goods", 0.06),
    ):
      await session.execute(
        text("""
          INSERT INTO chart_of_accounts (company_id, user_id, account_number, account_name, account_class, account_group, account_type, normal_balance,
                                         default_vat_treatment, default_vat_rate)
          VALUES (:c, :u, :a, :a, CAST(left(:a, 1) AS integer), left(:a, 2), 'expense', 'debit', :t, :r)
          ON CONFLICT (company_id, account_number) DO UPDATE SET default_vat_treatment = EXCLUDED.default_vat_treatment,
                 default_vat_rate = EXCLUDED.default_vat_rate
        """),
        {"c": company.company_id, "u": company.user_id, "a": account, "t": treatment, "r": None if rate is None else Decimal(str(rate))},
      )
    assert await fetch_chart_vat_treatments(session, s.company_id) == {"4057": {"default_vat_treatment": "reverse_charge_eu_goods", "default_vat_rate": 0.12}}

  async def test_loads_once_for_a_whole_batch_and_only_when_asked(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    load = _LoadChart({"6540": {"default_vat_treatment": "reverse_charge_eu_services", "default_vat_rate": None}})
    monkeypatch.setattr(chart_vat_treatments, "fetch_chart_vat_treatments", lambda *_: load())
    load_chart = chart_vat_treatments_loader(session, "company-1")
    assert load.calls == 0
    first = await load_chart()
    assert await load_chart() is first
    assert load.calls == 1

  async def test_retries_after_a_failed_load_instead_of_caching_the_failure(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fetch(*_: Any) -> dict[str, Any]:
      nonlocal calls
      calls += 1
      if calls == 1:
        raise RuntimeError("timeout")
      return {}

    monkeypatch.setattr(chart_vat_treatments, "fetch_chart_vat_treatments", fetch)
    load_chart = chart_vat_treatments_loader(session, "company-1")
    with pytest.raises(RuntimeError):
      await load_chart()
    assert await load_chart() == {}
    assert calls == 2
