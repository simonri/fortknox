"""Ports of src/lib/bokslut/__tests__/tax-adjustment-service.test.ts (15 cases) and tax-adjustment-loss-register.test.ts (9), over a
company in Postgres with the trial balance planted. The detection is api.reports.tax_adjustments, still a stub: the cases about it
wait for reports.api.14, and the save and the register's part of the snapshot run on a planted detection."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.closing.tax_adjustments import load_tax_adjustment_snapshot, save_tax_adjustments
from api.common.errors import is_period_lock_refusal
from api.reports import service as reports
from api.reports import tax_adjustments as ledger
from api.settings import settings
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Row = dict[str, Any]

pytestmark = pytest.mark.asyncio

needs_detection = pytest.mark.needs_stub("api.reports.tax_adjustments.build_tax_adjustment_items")


@pytest.fixture(autouse=True)
def balances(monkeypatch: pytest.MonkeyPatch) -> Row:
  """The planted trial balance, account number to its balance (debit-positive); `asked` is the closing entry mode it was read with."""
  books: Row = {"6992": 2_994, "8423": 2_250}

  async def trial_balance(*_: Any, closing_entry: str = "exclude", **__: Any) -> Row:
    asked = books.pop("asked", [])
    rows = [{"account_number": a, "closing_debit": Decimal(str(max(v, 0))), "closing_credit": Decimal(str(max(-v, 0)))} for a, v in books.items()]
    books["asked"] = [*asked, closing_entry]
    return {"rows": rows}

  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  return books


def book(balances: Row, **by_account: float) -> None:
  balances.clear()
  balances.update({account.removeprefix("on_"): amount for account, amount in by_account.items()})


_TYPES = {"manual:non_taxable_income": "non_taxable_income", "manual:deficit_carryforward": "deficit_carryforward", "account:8210": "non_taxable_income"}


async def saved(session: AsyncSession, seed: Seeded, source_key: str, amount: float, *, included: bool = True) -> None:
  source, _, name = source_key.partition(":")
  await session.execute(
    text("""
      INSERT INTO fiscal_period_tax_adjustments
        (company_id, user_id, fiscal_period_id, adjustment_type, source, source_key, description, account_number, amount, included)
      VALUES (:c, :u, :fp, :type, :source, :key, 'Sparad justering', :account, :amount, :included)
    """),
    {
      "c": seed.company_id,
      "u": seed.user_id,
      "fp": seed.fiscal_period_id,
      "type": _TYPES.get(source_key, "non_deductible_expense"),
      "source": "manual" if source == "manual" else "detected",
      "key": source_key,
      "account": None if source == "manual" else name,
      "amount": Decimal(str(amount)),
      "included": included,
    },
  )


async def load(session: AsyncSession, seed: Seeded, form: Any = "aktiebolag") -> Row:
  return await load_tax_adjustment_snapshot(session, seed.company_id, str(seed.fiscal_period_id), form)


def on_account(snapshot: Row, account: str) -> Row | None:
  return next((item for item in snapshot["items"] if item["accountNumber"] == account), None)


def detected(snapshot: Row, account: str) -> tuple[str, Any, bool]:
  item = on_account(snapshot, account)
  assert item is not None
  return item["adjustmentType"], item["amount"], item["included"]


@needs_detection
class TestLoadTaxAdjustmentSnapshot:
  async def test_reads_every_voucher_of_the_year_but_the_resultatavslut(self, session: AsyncSession, balances: Row) -> None:
    # A kontantmetod year-end carry or an accrual is a year_end voucher: its 6072 representation is the year's cost like any other.
    await load(session, await seed_company(session))
    assert balances["asked"] == ["exclude-final"]

  async def test_detects_account_balances_as_non_deductible_expenses(self, session: AsyncSession) -> None:
    snapshot = await load(session, await seed_company(session))
    assert (snapshot["nonDeductibleExpenses"], snapshot["nonTaxableIncome"]) == (5_244, 0)
    assert detected(snapshot, "6992") == ("non_deductible_expense", 2_994, True)
    assert detected(snapshot, "8423") == ("non_deductible_expense", 2_250, True)

  async def test_adds_representation_to_4_3c_and_tax_free_interest_to_4_5c(self, session: AsyncSession, balances: Row) -> None:
    book(balances, on_6992=7_035, on_8423=980, on_6072=1_209.82, on_8314=-82)
    snapshot = await load(session, await seed_company(session))
    assert (snapshot["nonDeductibleExpenses"], snapshot["nonTaxableIncome"]) == (Decimal("9224.82"), 82)
    assert detected(snapshot, "6072") == ("non_deductible_expense", Decimal("1209.82"), True)
    assert detected(snapshot, "8314") == ("non_taxable_income", 82, True)

  async def test_leaves_tax_free_allowances_alone(self, session: AsyncSession, balances: Row) -> None:
    # Tax-free for the employee, deductible for the company.
    book(balances, on_7321=1_500, on_7331=2_500)
    snapshot = await load(session, await seed_company(session))
    assert snapshot["nonDeductibleExpenses"] == 0
    assert (on_account(snapshot, "7321"), on_account(snapshot, "7331")) == (None, None)

  async def test_fails_loudly_when_the_company_row_cannot_be_resolved(self, session: AsyncSession) -> None:
    # Falling back to the base accounts would omit 3901 for an ekonomisk förening.
    with pytest.raises(Exception, match="entity_type"):
      await load_tax_adjustment_snapshot(session, UUID(int=1), str(UUID(int=2)))

  async def test_honors_saved_exclusions_and_includes_manual_adjustments(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    await saved(session, seed, "account:8423", 2_250, included=False)
    await saved(session, seed, "manual:non_deductible_expenses", 100)
    snapshot = await load(session, seed)
    assert (snapshot["nonDeductibleExpenses"], snapshot["deficitCarryforward"]) == (3_094, 0)
    assert detected(snapshot, "8423")[2] is False

  async def test_keeps_the_prior_year_deficit_in_its_own_total(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    await saved(session, seed, "manual:non_taxable_income", 1_000)
    await saved(session, seed, "manual:deficit_carryforward", 250_000.5)
    snapshot = await load(session, seed)
    assert (snapshot["nonTaxableIncome"], snapshot["deficitCarryforward"]) == (1_000, Decimal("250000.5"))
    (deficit,) = (item for item in snapshot["items"] if item["sourceKey"] == "manual:deficit_carryforward")
    assert (deficit["adjustmentType"], deficit["included"]) == ("deficit_carryforward", True)

  async def test_proposes_membership_fees_as_non_taxable_for_an_ekonomisk_forening_only(self, session: AsyncSession, balances: Row) -> None:
    book(balances, on_3901=-48_000, on_6992=1_000)
    seed = await seed_company(session)
    forening = await load(session, seed, "ekonomisk_forening")
    assert detected(forening, "3901") == ("non_taxable_income", 48_000, True)
    assert (forening["nonTaxableIncome"], forening["nonDeductibleExpenses"]) == (48_000, 1_000)
    ab = await load(session, seed)
    assert (on_account(ab, "3901"), ab["nonTaxableIncome"]) == (None, 0)

  async def test_never_proposes_a_debit_balance_on_3901_as_income(self, session: AsyncSession, balances: Row) -> None:
    book(balances, on_3901=500)
    snapshot = await load(session, await seed_company(session), "ekonomisk_forening")
    assert (detected(snapshot, "3901")[1], snapshot["nonTaxableIncome"]) == (0, 0)


@needs_detection
class TestDividendsOnSharesInAnAktiebolag:
  @pytest.fixture(autouse=True)
  def _dividends(self, balances: Row) -> None:
    book(balances, on_8210=-50_000, on_8012=-20_000)

  async def test_offers_each_dividend_account_unticked(self, session: AsyncSession) -> None:
    snapshot = await load(session, await seed_company(session))
    assert detected(snapshot, "8210") == ("non_taxable_income", 50_000, False)
    assert detected(snapshot, "8012") == ("non_taxable_income", 20_000, False)
    # Unconfirmed, the dividend stays in the tax base.
    assert snapshot["nonTaxableIncome"] == 0

  async def test_takes_a_confirmed_dividend_out_of_the_tax_base(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    await saved(session, seed, "account:8210", 50_000)
    snapshot = await load(session, seed)
    assert detected(snapshot, "8210")[2] is True
    # Filed on INK2S 4.5b (Utdelning), not the catch-all 4.5c.
    assert (snapshot["nonTaxableIncome"], snapshot["dividends"], (on_account(snapshot, "8210") or {})["ink2sField"]) == (50_000, 50_000, "7753")

  async def test_does_not_count_a_dividend_twice_when_it_was_typed_in_by_hand(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    await saved(session, seed, "manual:non_taxable_income", 50_000)
    assert (await load(session, seed))["nonTaxableIncome"] == 50_000

  async def test_is_offered_to_an_aktiebolag_only(self, session: AsyncSession) -> None:
    assert on_account(await load(session, await seed_company(session), "ekonomisk_forening"), "8210") is None


@needs_detection
class TestWriteDownsOfFinancialAssets:
  async def test_adds_a_write_down_back_on_4_3b_and_takes_its_reversal_out(self, session: AsyncSession, balances: Row) -> None:
    book(balances, on_6992=1_000, on_8271=1_250_000, on_8370=12_500, on_8281=-40_000)
    snapshot = await load(session, await seed_company(session))
    assert detected(snapshot, "8271") == ("non_deductible_expense", 1_250_000, True)
    assert detected(snapshot, "8281") == ("non_taxable_income", 40_000, True)
    assert [(on_account(snapshot, account) or {}).get("ink2sField") for account in ("8271", "8370", "8281")] == ["7652", "7652", None]
    # 4.3b is part of the non-deductible total, beside the 6992 on 4.3c.
    totals = [snapshot[key] for key in ("nonDeductibleExpenses", "financialWriteDowns", "nonTaxableIncome", "dividends")]
    assert totals == [1_263_500, 1_262_500, 40_000, 0]

  async def test_leaves_out_a_write_down_the_user_unticked(self, session: AsyncSession, balances: Row) -> None:
    book(balances, on_8370=12_500)
    seed = await seed_company(session)
    await saved(session, seed, "account:8370", 12_500, included=False)
    snapshot = await load(session, seed)
    assert (snapshot["nonDeductibleExpenses"], snapshot["financialWriteDowns"]) == (0, 0)


async def register_year(session: AsyncSession, seed: Seeded) -> Row:
  """100 000 brought forward, 20 000 of it behind the beloppsspärr; the row as the snapshot carries it."""
  row_id = await session.scalar(
    text("""
      INSERT INTO tax_loss_carryforwards (company_id, fiscal_period_id, brought_forward, amount_block_reduction, source,
                                          amount_block_applies, ownership_change_date, ownership_change_source, acquisition_cost, updated_by)
      VALUES (:c, :fp, 100000, 20000, 'tax_assessment', true, '2026-03-01', 'manual', 1, :u) RETURNING id
    """),
    {"c": seed.company_id, "u": seed.user_id, "fp": seed.fiscal_period_id},
  )
  return {
    "taxLossCarryforwardId": str(row_id),
    "broughtForward": 100_000,
    "amountBlockReduction": 20_000,
    "groupBlockReduction": 0,
    "deductible": 80_000,
    "source": "tax_assessment",
  }


@pytest.fixture
def switch(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  return lambda companies: monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", companies)


@needs_detection
class TestTheSnapshotWithTheUnderskottsregister:
  async def test_reads_nothing_from_the_register_while_the_switch_is_off(self, session: AsyncSession, switch: Callable[[str], None]) -> None:
    switch("")
    seed = await seed_company(session)
    await register_year(session, seed)
    await saved(session, seed, "manual:deficit_carryforward", 55_000)
    snapshot = await load(session, seed)
    assert snapshot["deficitCarryforward"] == 55_000
    assert "lossRegister" not in snapshot

  async def test_reads_nothing_for_a_form_that_does_not_file_ink2(self, session: AsyncSession, switch: Callable[[str], None]) -> None:
    switch("*")
    seed = await seed_company(session)
    await register_year(session, seed)
    assert "lossRegister" not in await load(session, seed, "enskild_firma")

  async def test_keeps_the_manual_figure_when_the_year_has_no_register_row(self, session: AsyncSession, switch: Callable[[str], None]) -> None:
    seed = await seed_company(session)
    switch(str(seed.company_id))
    await saved(session, seed, "manual:deficit_carryforward", 55_000)
    snapshot = await load(session, seed)
    assert (snapshot["deficitCarryforward"], snapshot["lossRegister"]) == (55_000, {"row": None, "overridden": False})

  async def test_prefills_from_the_register_net_of_the_sparrar(self, session: AsyncSession, switch: Callable[[str], None]) -> None:
    switch("*")
    seed = await seed_company(session)
    row = await register_year(session, seed)
    snapshot = await load(session, seed)
    assert (snapshot["deficitCarryforward"], snapshot["lossRegister"]) == (80_000, {"row": row, "overridden": False})
    (deficit,) = (item for item in snapshot["items"] if item["sourceKey"] == "manual:deficit_carryforward")
    assert (deficit["amount"], deficit["included"]) == (80_000, True)

  # A saved manual figure that differs overrides the register and says so; one equal to it does not.
  @pytest.mark.parametrize(("typed", "overridden"), [(60_000, True), (80_000, False)])
  async def test_lets_a_differing_manual_figure_override_the_register(
    self, session: AsyncSession, switch: Callable[[str], None], typed: int, overridden: bool
  ) -> None:
    switch("*")
    seed = await seed_company(session)
    await register_year(session, seed)
    await saved(session, seed, "manual:deficit_carryforward", typed)
    snapshot = await load(session, seed)
    assert (snapshot["deficitCarryforward"], snapshot["lossRegister"]["overridden"]) == (typed, overridden)


@pytest.fixture
def detection(monkeypatch: pytest.MonkeyPatch) -> Row:
  """A detection that finds 2 994 on 6992 and nothing on 6072, planted for the stub; `register` holds what the snapshot handed it of
  the underskottsregister."""
  planted: Row = {"register": []}
  accounts = [
    ledger.DetectedTaxAdjustmentAccount(number, f"account:{number}", "non_deductible_expense", description)
    for number, description in (("6072", "Representation, ej avdragsgill"), ("6992", "Övriga externa kostnader, ej avdragsgilla"))
  ]

  async def form_of(_session: Any, _company_id: Any, entity_type: Any = None) -> Any:
    return entity_type

  async def trial_balance(*_: Any) -> Row:
    return {"rows": []}

  async def persisted(*_: Any) -> list[Row]:
    return []

  def items(_form: Any, _rows: Any, _persisted: Any, deductible: Any) -> ledger.TaxAdjustmentItems:
    planted["register"].append(deductible)
    return ledger.TaxAdjustmentItems([{"sourceKey": "account:6992", "source": "detected", "amount": Decimal(2_994)}], False)

  monkeypatch.setattr(ledger, "resolve_form_for_adjustments", form_of)
  monkeypatch.setattr(ledger, "load_tax_adjustment_trial_balance", trial_balance)
  monkeypatch.setattr(ledger, "load_persisted_tax_adjustments", persisted)
  monkeypatch.setattr(ledger, "build_tax_adjustment_items", items)
  monkeypatch.setattr(ledger, "summarize_tax_adjustments", lambda found: {"items": found})
  monkeypatch.setattr(ledger, "detected_tax_adjustment_accounts", lambda _form: accounts)
  return planted


class TestTheRegisterHandedToTheDetection:
  async def test_hands_over_what_the_register_deducts_and_answers_its_row(self, session: AsyncSession, switch: Callable[[str], None], detection: Row) -> None:
    switch("*")
    seed, other = await seed_company(session), await seed_company(session)
    row = await register_year(session, seed)
    assert (await load(session, seed))["lossRegister"] == {"row": row, "overridden": False}
    assert (await load(session, other))["lossRegister"] == {"row": None, "overridden": False}
    assert detection["register"] == [80_000, None]

  @pytest.mark.parametrize(("companies", "form"), [("", "aktiebolag"), ("*", "enskild_firma"), ("*", None)])
  async def test_does_not_read_a_register_that_is_not_open(
    self, session: AsyncSession, switch: Callable[[str], None], detection: Row, companies: str, form: Any
  ) -> None:
    switch(companies)
    seed = await seed_company(session)
    await register_year(session, seed)
    assert "lossRegister" not in await load(session, seed, form)
    assert detection["register"] == [None]


async def save(session: AsyncSession, seed: Seeded, deficit: Any, ticked: dict[str, bool] | None = None, **manual: Any) -> dict[str, tuple[Any, bool]]:
  """Save the choices; what the table holds after it, source key to (amount, included)."""
  body = {
    "manualAdjustments": {"nonDeductibleExpenses": Decimal(0), "nonTaxableIncome": Decimal(0), "deficitCarryforward": Decimal(deficit), **manual},
    "detectedAccounts": ticked or {},
  }
  await save_tax_adjustments(session, seed.company_id, str(seed.fiscal_period_id), seed.user_id, body, "aktiebolag")
  rows = await session.execute(
    text("SELECT source_key, amount, included FROM fiscal_period_tax_adjustments WHERE company_id = :c AND fiscal_period_id = :fp"),
    {"c": seed.company_id, "fp": seed.fiscal_period_id},
  )
  return {row.source_key: (row.amount, row.included) for row in rows}


@pytest.mark.usefixtures("detection")
class TestSaveTaxAdjustments:
  async def test_stores_the_figure_as_typed_while_the_switch_is_off(self, session: AsyncSession, switch: Callable[[str], None]) -> None:
    switch("")
    seed = await seed_company(session)
    await register_year(session, seed)
    assert (await save(session, seed, 80_000))["manual:deficit_carryforward"] == (80_000, True)

  async def test_stores_no_override_when_the_figure_is_the_registers(self, session: AsyncSession, switch: Callable[[str], None]) -> None:
    # So a later change in the register flows into this year.
    switch("*")
    seed = await seed_company(session)
    await register_year(session, seed)
    assert (await save(session, seed, 80_000))["manual:deficit_carryforward"] == (0, False)

  async def test_stores_a_different_figure_as_the_override(self, session: AsyncSession, switch: Callable[[str], None]) -> None:
    switch("*")
    seed = await seed_company(session)
    await register_year(session, seed)
    assert (await save(session, seed, 50_000))["manual:deficit_carryforward"] == (50_000, True)

  async def test_stores_every_account_and_manual_figure_and_replaces_them_on_the_next_save(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    assert await save(session, seed, 0, {"6992": True, "4010": True}, nonDeductibleExpenses=Decimal("100.255"), nonTaxableIncome=Decimal(40)) == {
      "account:6072": (0, False),
      "account:6992": (2_994, True),
      "manual:non_deductible_expenses": (Decimal("100.26"), True),
      "manual:non_taxable_income": (40, True),
      "manual:deficit_carryforward": (0, False),
    }
    again = await save(session, seed, 7)
    assert [again[key] for key in ("account:6992", "manual:non_taxable_income", "manual:deficit_carryforward")] == [(2_994, False), (0, False), (7, True)]
    assert len(again) == 5

  async def test_a_locked_year_refuses_the_save_as_a_period_lock(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": seed.fiscal_period_id})
    with pytest.raises(RuntimeError, match=r"Failed to save tax adjustments: .*locked for tax adjustments") as refusal:
      await save(session, seed, 0)
    assert is_period_lock_refusal(refusal.value)
