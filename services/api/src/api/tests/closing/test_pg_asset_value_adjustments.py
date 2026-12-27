"""Posting a nedskrivning and its reversal (ÅRL 4:5, K3 27): the postValueAdjustment cases of
src/lib/bokslut/assets/__tests__/value-adjustments.test.ts, against the real engine, chart and register."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.service import AssetValueAdjustmentBlockedError
from api.closing import asset_value_adjustments
from api.closing.asset_disposal import AssetAlreadyDisposedError
from api.closing.asset_register import AssetNotFoundError
from api.closing.asset_value_adjustments import value_adjustment_business_event
from api.closing.asset_write_downs import net_written_down
from api.tests.assets.pg_assets import commit_building_depreciation as commit_depreciation
from api.tests.assets.pg_assets import insert_component, insert_draft, run
from api.tests.bookkeeping.engine_api05 import insert_accounts
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True)
class Company:
  session: AsyncSession
  seed: Seeded
  years: Mapping[int, UUID]

  async def building(self, asset_account: str = "1110", accumulated: str = "1119") -> str:
    """1 000 000 kr over 50 years from 2024."""
    asset_id = uuid4()
    await run(
      self.session,
      """
        INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months,
                            depreciation_method, bas_asset_account, bas_accumulated_account, bas_expense_account)
        VALUES (:id, :u, :c, 'Kontorshus', 'building', '2024-01-01', 1000000, 0, 600, 'linear', :asset, :accumulated, '7821')
      """,
      id=asset_id,
      u=self.seed.user_id,
      c=self.seed.company_id,
      asset=asset_account,
      accumulated=accumulated,
    )
    return str(asset_id)

  async def depreciate(self, asset_id: str, amount: int, *years: int, accumulated: str = "1119", split: tuple[UUID, ...] = ()) -> None:
    for year in years:
      period = self.years[year]
      lines: list[tuple[str, int | Decimal, int | Decimal]] = [("7821", amount, 0), (accumulated, 0, amount)]
      entry = await insert_draft(self.session, self.seed, lines, source_type="year_end", entry_date=date(year, 12, 31), fiscal_period_id=period)
      charges = [{"component_id": str(c), "amount": amount // len(split), "expected_opening_amount": 0, "expected_opening_date": None} for c in split]
      await commit_depreciation(self.session, self.seed, UUID(asset_id), entry, amount, charges or None, fiscal_period_id=period)

  async def adjust(self, asset_id: str, year: int, recoverable: int, kind: str = "impairment", reason: str = "Marknadsvärdet har fallit.") -> dict[str, Any]:
    input_ = {"kind": kind, "fiscal_period_id": str(self.years[year]), "recoverable_amount": Decimal(recoverable), "reason": reason}
    return await asset_value_adjustments.post_value_adjustment(self.session, self.seed.company_id, self.seed.user_id, asset_id, input_)


@pytest_asyncio.fixture
async def company(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Company:
  fake_engine_owner_stubs(monkeypatch)
  seed = await seed_company(session)
  await insert_accounts(session, seed.company_id, seed.user_id, "1110", "1118", "1119", "1120", "1129", "7720", "7770", "7821")
  years = {2026: seed.fiscal_period_id}
  for year in (2024, 2025, 2027):
    start, end = date(year, 1, 1), date(year, 12, 31)
    years[year] = await insert_fiscal_period(session, seed.user_id, seed.company_id, name=str(year), period_start=start, period_end=end)
  return Company(session, seed, years)


def booked(entry: Mapping[str, Any]) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in entry["lines"]]


async def test_drafts_a_system_voucher_on_the_balansdag_and_commits_it_with_the_register_rows(company: Company, monkeypatch: pytest.MonkeyPatch) -> None:
  asset_id = await company.building()
  await company.depreciate(asset_id, 20_000, 2024, 2025, 2026)
  drafts: list[Any] = []
  commits: list[Any] = []

  async def draft(*args: Any, **_: Any) -> dict[str, Any]:
    drafts.append(args[3])
    return {"id": "draft-1", "fiscal_period_id": args[3]["fiscal_period_id"]}

  async def commit(*args: Any, **_: Any) -> dict[str, Any]:
    commits.append(args[3:])
    return {"entry": {"id": "draft-1"}}

  monkeypatch.setattr(engine, "create_draft_entry", draft)
  monkeypatch.setattr(engine, "commit_asset_value_adjustment", commit)
  await company.adjust(asset_id, 2026, 700_000, reason="  Marknadsvärdet har fallit.  ")
  assert (drafts[0]["entry_date"], drafts[0]["source_type"], drafts[0]["fiscal_period_id"]) == ("2026-12-31", "system", str(company.years[2026]))
  assert drafts[0]["description"] == "Nedskrivning: Kontorshus"
  assert commits[0][0]["id"] == "draft-1"
  assert commits[0][1] == {
    "asset_id": asset_id,
    "kind": "impairment",
    "adjustment_date": "2026-12-31",
    "amount": 240_000,
    "recoverable_amount": 700_000,
    "reason": "Marknadsvärdet har fallit.",
    "expense_account": "7720",
    "accumulated_account": "1118",
  }


async def test_adds_1128_to_the_chart_and_books_the_write_down_there(company: Company) -> None:
  # Förbättringsutgifter på annans fastighet: the write-down stays in the asset's own balance-sheet post.
  asset_id = await company.building("1120", "1129")
  await company.depreciate(asset_id, 20_000, 2024, 2025, 2026, accumulated="1129")
  result = await company.adjust(asset_id, 2026, 700_000, reason="Hyresavtalet sägs upp i förtid.")
  account = await company.session.execute(
    text("SELECT sru_code, normal_balance FROM chart_of_accounts WHERE company_id = :c AND account_number = '1128'"), {"c": company.seed.company_id}
  )
  assert tuple(account.one()) == ("7216", "credit")
  assert ("1128", 0, 240_000) in booked(result["entry"])
  assert [row["accumulated_account"] for row in result["asset"]["value_adjustments"]] == ["1128"]


async def test_posts_a_write_down_then_its_reversal_through_the_same_12x8(company: Company) -> None:
  asset_id = await company.building()
  await company.depreciate(asset_id, 20_000, 2024, 2025, 2026)
  written = await company.adjust(asset_id, 2026, 700_000)
  assert (written["entry"]["status"], str(written["entry"]["entry_date"]), booked(written["entry"])) == (
    "posted",
    "2026-12-31",
    [("7720", 240_000, 0), ("1118", 0, 240_000)],
  )
  assert net_written_down(written["asset"]) == 240_000

  await company.depreciate(asset_id, 14_894, 2027)
  reversed_ = await company.adjust(asset_id, 2027, 1_000_000, "impairment_reversal")
  assert booked(reversed_["entry"]) == [("1118", 234_894, 0), ("7770", 0, 234_894)]
  assert reversed_["entry"]["description"] == "Återföring av nedskrivning: Kontorshus"
  assert net_written_down(reversed_["asset"]) == 5_106
  with pytest.raises(AssetValueAdjustmentBlockedError) as refused:
    await company.adjust(asset_id, 2026, 600_000)
  assert refused.value.reason == "later_depreciation_posted"


async def test_a_component_assets_write_down_has_a_row_per_component(company: Company) -> None:
  asset_id = await company.building()
  acquired = date(2024, 1, 1)
  roof = await insert_component(company.session, company.seed, UUID(asset_id), "Tak", 200_000, 300, acquired=acquired, sort=0)
  frame = await insert_component(company.session, company.seed, UUID(asset_id), "Stomme", 800_000, 1200, acquired=acquired, sort=1)
  await company.depreciate(asset_id, 16_000, 2024, 2025, 2026, split=(roof, frame))
  result = await company.adjust(asset_id, 2026, 852_000)
  rows = {row["component_id"]: row["amount"] for row in result["asset"]["value_adjustments"]}
  assert rows == {str(roof): Decimal("18487.39"), str(frame): Decimal("81512.61")}


async def test_an_unknown_or_disposed_asset_and_a_locked_year_are_refused(company: Company) -> None:
  with pytest.raises(AssetNotFoundError):
    await company.adjust(str(uuid4()), 2026, 0)
  asset_id = await company.building()
  await run(company.session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :p", p=company.years[2025])
  with pytest.raises(AssetValueAdjustmentBlockedError) as refused:
    await company.adjust(asset_id, 2025, 0)
  assert refused.value.reason == "period_locked"
  await run(company.session, "UPDATE assets SET disposed_at = '2026-05-01', disposed_proceeds = 0 WHERE id = :a", a=UUID(asset_id))
  with pytest.raises(AssetAlreadyDisposedError):
    await company.adjust(asset_id, 2026, 0)


async def test_the_event_says_what_happened_to_the_asset() -> None:
  basis = {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": "op-1"}}
  written = value_adjustment_business_event("a-1", "impairment", Decimal(240_000), "2026-12-31", basis)  # type: ignore[arg-type]
  assert written["mappingVersion"].startswith("se.asset-value-adjustment@")
  assert {key: written[key] for key in ("kind", "category", "occurredOn", "subject", "amount", "amountSek", "pendingOperationId")} == {  # type: ignore[literal-required]
    "kind": "asset.impaired",
    "category": None,
    "occurredOn": "2026-12-31",
    "subject": {"type": "asset", "id": "a-1"},
    "amount": 240_000,
    "amountSek": 240_000,
    "pendingOperationId": "op-1",
  }
  reversal = value_adjustment_business_event("a-1", "impairment_reversal", Decimal(1), "2027-12-31", basis)  # type: ignore[arg-type]
  assert reversal["kind"] == "asset.impairment_reversed"
