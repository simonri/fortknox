"""Ports of src/lib/reports/ink3/__tests__/ink3-engine.test.ts and the generator's cases of generate.test.ts (the PDF and the inputs
service are in test_ink3_routes.py).

A closed calendar year 2026 for an ideell förening. Balance (closed books): 1930 50 000 D, 2068 20 000 C, 2069 18 000 C, 2440
12 000 C. Result (before the resultatavslut): 3901 42 000 C (medlemsavgifter), 3010 120 000 C, 3990 10 000 C, 4010 60 000 D, 5010
80 000 D, 6110 14 000 D: årets resultat 18 000."""

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.reports import trial_balance
from api.reports.ink3.account_mapping import FieldTarget, ink3_account_target
from api.reports.ink3.engine import INK3R_SIGN_RECLASSIFICATION_ROUTES, Ink3EngineInput, Ink3WrongLegalFormError, compute_ink3_underlag, generate_ink3_underlag
from api.reports.ink3.field_table import INK3_FIELD_TABLES, Ink3PeriodNotSupportedError
from api.reports.ink3.inputs import _parse_row, load_ink3_inputs
from api.reports.ink3.types import Ink3Field, Ink3Inputs, Ink3Result
from api.reports.sign_reclassification import SIGN_RECLASSIFICATION_RULES
from api.tests.reports.conftest import Books
from sqlalchemy import text

TABLE = INK3_FIELD_TABLES["2026P4"]

CLOSED = {"1930": 50_000, "2068": -20_000, "2069": -18_000, "2440": -12_000}
PRE_CLOSING = {
  "1930": 50_000,
  "2068": -20_000,
  "2440": -12_000,
  "3901": -42_000,
  "3010": -120_000,
  "3990": -10_000,
  "4010": 60_000,
  "5010": 80_000,
  "6110": 14_000,
}
NO_INPUTS: Ink3Inputs = {"allmannyttig": None, "accountTreatments": {}, "fieldOverrides": {}}


def tb(balances: dict[str, int]) -> list[dict[str, Any]]:
  """Trial balance rows from signed balances (debit positive)."""
  return [
    {"account_number": a, "account_name": f"Konto {a}", "closing_debit": Decimal(max(b, 0)), "closing_credit": Decimal(max(-b, 0))} for a, b in balances.items()
  ]


def classified(field_overrides: dict[str, Any] | None = None, *, allmannyttig: bool = True, **treatments: Any) -> Ink3Inputs:
  named: dict[str, Any] = {"3010": "taxable", "3990": "exempt", "4010": "taxable", "5010": "shared"}
  return {
    "allmannyttig": allmannyttig,
    "accountTreatments": {**named, **{key.removeprefix("k"): value for key, value in treatments.items()}},
    "fieldOverrides": field_overrides or {},
  }


def run(inputs: Ink3Inputs = NO_INPUTS, *, closed: dict[str, int] | None = None, pre_closing: dict[str, int] | None = None, **given: Any) -> Ink3Result:
  defaults: dict[str, Any] = {"closing_account": "2069", "fonder": [], "closing_year": 2026, "is_closed": True, "has_linked_closing_entry": True}
  return compute_ink3_underlag(
    Ink3EngineInput(table=TABLE, inputs=inputs, closed_rows=tb(closed or CLOSED), pre_closing_rows=tb(pre_closing or PRE_CLOSING), **{**defaults, **given})
  )


def field(result: Any, code: str) -> Ink3Field:
  return next(f for f in result["fields"] if f["code"] == code)


def values(result: Any, *codes: str) -> list[Any]:
  return [field(result, code)["value"] for code in codes]


def said(result: Any) -> str:
  return " ".join(result["warnings"])


class TestInk3rFromTheBooks:
  def test_the_balance_sheet_is_the_closed_books_and_ties_out(self) -> None:
    r = run()
    assert values(r, "8730", "8735", "8742") == [50_000, 38_000, 12_000]
    assert [line["accountNumber"] for line in field(r, "8735")["accounts"]] == ["2068", "2069"]
    assert (r["totals"]["totalAssets"], r["totals"]["totalEquityLiabilities"]) == (50_000, 50_000)
    assert "inte i balans" not in said(r)

  def test_the_bookkeeping_column_is_the_books_before_the_resultatavslut(self) -> None:
    r = run()
    assert values(r, "8650", "8653", "8654", "8750", "8751", "8663", "8763") == [42_000, 120_000, 10_000, 60_000, 94_000, 18_000, 0]
    assert field(r, "8651")["source"] == "books"
    assert r["totals"]["bookkeepingResult"] == 18_000
    assert "stämmer inte med det bokförda resultatet" not in said(r)

  def test_warns_when_2069_does_not_match_the_income_statement(self) -> None:
    r = run(closed={**CLOSED, "2069": -17_000, "2068": -21_000})
    assert "Årets resultat enligt resultaträkningen (18000 kr) stämmer inte med det bokförda resultatet på konto 2069 (17000 kr)." in r["warnings"]


class TestTheTaxableColumn:
  def test_taxable_counts_exempt_drops_and_shared_and_unclassified_wait(self) -> None:
    r = run(classified())
    assert values(r, "8673", "8674", "8770", "8685") == [120_000, 0, 60_000, 60_000]
    assert field(r, "8674")["needsInput"] is False
    waiting = field(r, "8771")
    assert (waiting["value"], waiting["needsInput"], waiting["needsInputReason"]) == (0, True, "unclassified_account")
    assert (r["totals"]["taxableResult"], r["complete"]) == (60_000, False)
    assert "1 ruta behöver din bedömning" in said(r)

  def test_a_ruta_fed_only_by_a_shared_account_is_shared(self) -> None:
    waiting = field(run(classified(k6110="exempt")), "8771")
    assert (waiting["needsInput"], waiting["needsInputReason"]) == (True, "shared_account")

  def test_the_accounts_to_classify_never_have_medlemsavgifter(self) -> None:
    listed = [(a["accountNumber"], a["ruta"], a["amount"], a["treatment"]) for a in run(classified())["accounts"]]
    assert listed == [
      ("3010", "6.4", 120_000, "taxable"),
      ("3990", "6.5", 10_000, "exempt"),
      ("4010", "6.6", 60_000, "taxable"),
      ("5010", "6.7", 80_000, "shared"),
      ("6110", "6.7", 14_000, None),
    ]

  def test_the_users_figure_for_a_waiting_ruta_is_carried_through(self) -> None:
    r = run(classified({"8771": 30_000}, k6110="exempt"))
    entered = field(r, "8771")
    assert (entered["value"], entered["computed"], entered["source"], entered["needsInput"]) == (30_000, 0, "override", False)
    assert values(r, "8685", "8686", "8695") == [30_000, 30_000, 30_000]
    assert r["complete"] is True

  def test_a_sum_is_never_overridden_and_it_says_so(self) -> None:
    r = run(classified({"8695": 1, "8663": 5}))
    assert values(r, "8695", "8663") == [60_000, 18_000]
    assert field(r, "8695")["overridable"] is False
    assert "8663, 8695 används inte" in said(r)

  def test_unused_codes_are_listed_in_the_order_js_enumerates_them(self) -> None:
    assert "fältkod 1000, 9999, 0999 används inte" in said(run(classified({"0999": 1, "9999": 1, "1000": 1})))

  def test_an_override_replaces_a_books_figure_in_the_bookkeeping_column_too(self) -> None:
    r = run(classified({"8654": 9_000}))
    entered = field(r, "8654")
    assert (entered["value"], entered["computed"], entered["source"]) == (9_000, 10_000, "override")
    assert values(r, "8663") == [17_000]


class TestNetRows:
  def test_8810_nets_between_aterforing_and_avsattning(self) -> None:
    assert values(run(pre_closing={**PRE_CLOSING, "8810": -5_000, "4010": 65_000}), "8659", "8760") == [5_000, 0]
    assert values(run(pre_closing={**PRE_CLOSING, "8810": 2_000, "8811": 3_000, "4010": 55_000}), "8659", "8760") == [0, 5_000]

  def test_a_net_loss_on_6_11_is_in_its_minus_box_in_both_columns(self) -> None:
    r = run(classified(k8012="taxable", k8020="taxable"), pre_closing={**PRE_CLOSING, "8012": -1_000, "8020": 3_000, "4010": 58_000})
    assert values(r, "8655", "8755", "8775", "8675") == [0, 2_000, 2_000, 0]


FOND = {"account_number": "2125", "cohort_year": 2025, "balance": 100_000, "opening_balance": 100_000, "must_return_this_year": False}


class TestInk3s:
  def test_7_1_to_7_8_sum_by_their_printed_sign(self) -> None:
    assert values(run(classified({"8771": 0, "8787": 5_000, "8689": 700, "8789": 200})), "8695", "8795") == [60_000 - 5_000 + 700 - 200, 0]
    loss = run(classified({"8771": 0, "8787": 70_000}))
    assert values(loss, "8695", "8795") == [0, 10_000]
    assert loss["totals"]["taxableSurplus"] == -10_000

  def test_7_5a_comes_from_the_fonder_at_the_start_of_the_year(self) -> None:
    fonder = [FOND, {**FOND, "account_number": "2126", "cohort_year": 2026, "balance": 40_000, "opening_balance": 0}]
    schablon = field(run(classified(), fonder=fonder), "8688")
    # The 2026 rate, 2,55 %, on the 100 000 kr opening balance.
    assert (schablon["value"], schablon["computed"], schablon["source"], schablon["needsInput"]) == (2_550, 2_550, "computed", False)

  def test_it_asks_for_7_5a_without_a_rate_and_for_7_5c_when_a_fond_was_returned(self) -> None:
    r = run(fonder=[{**FOND, "balance": 0, "opening_balance": 10_000}], closing_year=2031)
    schablon = field(r, "8688")
    assert (schablon["value"], schablon["needsInput"], schablon["needsInputReason"]) == (None, True, "not_computable")
    assert "ruta 7.5a" in said(r)
    assert "ruta 7.5c" in said(r)

  def test_entered_values_are_inputs_empty_until_entered(self) -> None:
    r = run()
    empty = field(r, "8787")
    assert (empty["value"], empty["computed"], empty["source"], empty["needsInput"]) == (None, None, "input", False)
    assert (field(r, "8040")["value"], field(r, "8040")["source"]) == (None, "input")

  def test_warns_when_both_boxes_of_a_pair_are_ticked(self) -> None:
    assert "8040 och 8041" in said(run(classified({"8040": True, "8041": True})))


class TestInk3sufAndTheFilingMap:
  SUF = {"8822": True, "8620": "Kulturarv", "8640": 42_000, "8614": 25}

  def test_ink3suf_only_when_the_user_states_the_forening_is_allmannyttig(self) -> None:
    yes = run(classified({"8771": 0, **self.SUF}))
    assert yes["sufApplicable"] is True
    assert yes["filing"].items() >= {**self.SUF, "8822": "X"}.items()
    no = run(classified({"8771": 0, **self.SUF}, allmannyttig=False))
    assert no["sufApplicable"] is False
    assert not no["filing"].keys() & self.SUF.keys()

  def test_it_files_non_zero_amounts_and_leaves_zeros_out(self) -> None:
    filing = run(classified({"8771": 0, **self.SUF}))["filing"]
    assert filing.items() >= {"8730": 50_000, "8650": 42_000, "8653": 120_000, "8673": 120_000, "8663": 18_000, "8695": 60_000}.items()
    assert not filing.keys() & {"8674", "8763"}

  def test_it_leaves_out_only_the_text_js_trims_to_nothing(self) -> None:
    assert "8620" not in run(classified({"8620": "\ufeff "}))["filing"]
    assert run(classified({"8620": "\x1c"}))["filing"]["8620"] == "\x1c"

  def test_it_asks_for_the_allmannyttig_statement_until_it_is_made(self) -> None:
    r = run()
    assert r["complete"] is False
    assert "Ange om föreningen är allmännyttig" in said(r)


class TestChecks:
  def test_a_credit_skattekonto_moves_to_skatteskulder(self) -> None:
    moved = {"1630": -4_000, "1930": 54_000}
    r = run(closed={**CLOSED, **moved}, pre_closing={**PRE_CLOSING, **moved})
    assert values(r, "8728", "8741") == [0, 4_000]
    assert "redovisats som skatteskuld" in said(r)

  def test_every_sign_rules_accounts_sit_on_the_box_it_moves_from(self) -> None:
    for rule in SIGN_RECLASSIFICATION_RULES:
      targets = {ink3_account_target(str(a)) for start, end in rule.ranges for a in range(int(start), int(end) + 1)}
      assert targets - {None} == {FieldTarget(INK3R_SIGN_RECLASSIFICATION_ROUTES[rule.id][0])}

  def test_accounts_without_a_box_are_named(self) -> None:
    assert "7700 (Konto 7700)" in said(run(pre_closing={**PRE_CLOSING, "7700": 1_000, "4010": 59_000}))

  def test_warns_when_a_non_negative_ruta_comes_out_negative(self) -> None:
    r = run(pre_closing={**PRE_CLOSING, "8310": 500, "4010": 59_500})
    assert values(r, "8657") == [-500]
    assert "Ruta 6.13 (fältkod 8657) blir -500 kr" in said(r)

  def test_an_open_year_may_still_change_and_ties_with_the_unclosed_result(self) -> None:
    r = run(closed=PRE_CLOSING, is_closed=False, has_linked_closing_entry=False)
    assert "inte stängt" in said(r)
    assert r["totals"]["totalEquityLiabilities"] == 50_000
    assert "inte i balans" not in said(r)


@pytest.fixture
def forening(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """The closed and pre-closing books of generate.test.ts."""

  async def balance(_session: Any, _company: Any, _period: Any, *, closing_entry: str) -> dict[str, Any]:
    closed = {"1930": 30_000, "2069": -10_000, "2068": -20_000}
    open_ = {"1930": 30_000, "2068": -20_000, "3901": -15_000, "3010": -5_000, "5010": 10_000}
    return {"rows": tb(closed if closing_entry == "include" else open_)}

  read = AsyncMock(side_effect=balance)
  monkeypatch.setattr(trial_balance, "generate_trial_balance", read)
  return read


@pytest.mark.asyncio
class TestGenerate:
  async def test_it_reads_the_period_the_form_the_inputs_and_both_trial_balances(self, books: Books, forening: AsyncMock) -> None:
    await books.settings(company_name="Föreningen", org_number="802400-0000", entity_type="ideell_forening")
    await books.insert(
      "ink3_underlag_inputs",
      fiscal_period_id=books.period_id,
      allmannyttig=True,
      account_treatments={"3010": "taxable", "5010": "exempt"},
      field_overrides={"8822": True},
      updated_by=books.user_id,
    )
    underlag = await generate_ink3_underlag(books.session, books.company_id, books.period_id)
    assert underlag["fiscalYear"]["end"] == "2026-12-31"
    assert underlag["beskattningsperiod"] == "2026P4"
    assert "INK3R_SKV2003-33-02-26-07.xls" in underlag["fieldTable"]["files"]
    assert underlag["companyInfo"] == {"companyName": "Föreningen", "orgNumber": "802400-0000"}
    assert (underlag["allmannyttig"], underlag["complete"]) == (True, True)
    assert underlag["filing"].items() >= {"8650": 15_000, "8653": 5_000, "8673": 5_000, "8751": 10_000, "8663": 10_000, "8822": "X"}.items()
    assert [call.kwargs["closing_entry"] for call in forening.await_args_list] == ["include", "exclude-final"]

  async def test_7_5a_is_the_schablonintakt_on_the_fonder_carried_into_the_year(self, books: Books, forening: AsyncMock) -> None:
    await books.settings(entity_type="ideell_forening")
    await books.verifikat("2025-12-31", ("8811", 100_000, 0), ("2125", 0, 100_000))
    await books.verifikat("2026-12-31", ("2125", 40_000, 0), ("8819", 0, 40_000))
    underlag = await generate_ink3_underlag(books.session, books.company_id, books.period_id)
    assert field(underlag, "8688")["computed"] == 2_550
    assert "En periodiseringsfond har återförts under året" in said(underlag)

  async def test_only_well_formed_inputs_are_read_off_a_row(self, books: Books) -> None:
    """The table's CHECKs refuse such a row; the reader leaves them out all the same."""
    assert await load_ink3_inputs(books.session, books.company_id, books.period_id) == NO_INPUTS
    row = {
      "allmannyttig": None,
      "account_treatments": {"3010": "shared", "4010": "maybe", "1930": "taxable"},
      "field_overrides": {"8787": 5_000, "87": 1, "8620": "Kulturarv", "8040": True, "8640": [1]},
    }
    kept = {"allmannyttig": None, "accountTreatments": {"3010": "shared"}, "fieldOverrides": {"8787": 5_000, "8620": "Kulturarv", "8040": True}}
    assert _parse_row(row) == kept
    assert _parse_row({"allmannyttig": True, "account_treatments": None, "field_overrides": []}) == {**NO_INPUTS, "allmannyttig": True}

  async def test_a_form_that_does_not_file_ink3_is_refused(self, books: Books, forening: AsyncMock) -> None:
    await books.settings(entity_type="aktiebolag")
    with pytest.raises(Ink3WrongLegalFormError):
      await generate_ink3_underlag(books.session, books.company_id, books.period_id)
    forening.assert_not_awaited()

  @staticmethod
  async def _ending(books: Books, end: str) -> str:
    await books.settings(entity_type="ideell_forening")
    await books.session.execute(text("DELETE FROM fiscal_periods WHERE id = :id"), {"id": books.period_id})
    start = f"{int(end[:4]) - 1}-{end[5:7]}-01" if end[5:7] != "06" else "2025-07-01"
    return await books.insert("fiscal_periods", name="Brutet år", period_start=start, period_end=end)

  async def test_the_rakenskapsar_has_its_own_period_when_an_earlier_edition_covers_it(self, books: Books, forening: AsyncMock) -> None:
    underlag = await generate_ink3_underlag(books.session, books.company_id, await self._ending(books, "2027-04-30"))
    assert (underlag["beskattningsperiod"], underlag["fieldTable"]["beskattningsperiod"]) == ("2027P1", "2026P4")

  async def test_a_rakenskapsar_without_a_pinned_field_table_is_refused(self, books: Books, forening: AsyncMock) -> None:
    with pytest.raises(Ink3PeriodNotSupportedError):
      await generate_ink3_underlag(books.session, books.company_id, await self._ending(books, "2026-06-30"))

  async def test_another_companys_period_is_not_found(self, books: Books, forening: AsyncMock) -> None:
    with pytest.raises(LookupError, match="Fiscal period not found"):
      await generate_ink3_underlag(books.session, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", books.period_id)
