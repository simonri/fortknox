"""The K3 35.18 split (src/lib/bokslut/assets/__tests__/transition-split.test.ts): the components hold the asset's cost and
accumulated depreciation unchanged; the accumulated depreciation follows the depreciated components' carrying amounts and never
lands on mark."""

from decimal import Decimal
from typing import Any

from api.closing.asset_transition_split_rows import TransitionSplitFigures, months_used_before, transition_split_rows
from api.closing.component_depreciation import compute_component_depreciation

# 2016-2025: ten years at 1.2 %.
FIGURES = TransitionSplitFigures(Decimal(1_000_000), Decimal(120_000), "2016-01-01", "2026-01-01")


def part(name: str, carrying: int, life: int | None, salvage: int = 0) -> dict[str, Any]:
  return {"name": name, "carrying_amount": Decimal(carrying), "useful_life_months": life, "salvage_value": Decimal(salvage)}


BUILDING = [part("Stomme", 600_000, 1200), part("Tak", 180_000, 480), part("Mark", 100_000, None)]


def refusal(*components: dict[str, Any]) -> str:
  rows, errors = transition_split_rows(FIGURES, components)
  assert rows == []
  return " ".join(errors)


def test_carries_the_accumulated_depreciation_into_the_depreciated_components_by_carrying_amount() -> None:
  rows, errors = transition_split_rows(FIGURES, BUILDING)
  assert errors == []
  assert [(row["name"], row["cost"], row["useful_life_months"], row["salvage_value"], row["opening_accumulated_depreciation"]) for row in rows] == [
    ("Stomme", Decimal("692307.69"), 1200, 0, Decimal("92307.69")),
    ("Tak", Decimal("207692.31"), 480, 0, Decimal("27692.31")),
    ("Mark", 100_000, None, 0, 0),
  ]
  assert sum(row["cost"] for row in rows) == 1_000_000
  assert sum(row["opening_accumulated_depreciation"] for row in rows) == 120_000


def test_needs_the_carrying_amounts_to_add_up_to_the_asset_at_the_transition() -> None:
  assert "880000 kr (nu 800000 kr)" in refusal(part("Stomme", 600_000, 1200), part("Tak", 200_000, 480))


def test_refuses_one_component_a_life_run_out_a_salvage_above_the_carrying_amount_and_all_of_it_on_mark() -> None:
  assert transition_split_rows(FIGURES, [part("Allt", 880_000, 600)])[1] == ["Dela upp tillgången på minst två betydande komponenter (K3 punkt 17.4)."]
  errors = refusal(part("Stomme", 780_000, 120), part("Tak", 100_000, 480, 150_000))
  assert "Stomme: nyttjandeperioden" in errors
  assert "Tak: restvärdet" in errors
  assert "inte till mark" in refusal(part("Mark", 440_000, None), part("Tomt", 440_000, None))


def test_counts_the_months_of_use_from_the_depreciation_start() -> None:
  assert (months_used_before("2016-01-01", "2026-01-01"), months_used_before("2025-07-15", "2026-01-01")) == (120, 5)


def test_the_component_engine_continues_from_the_k2_carrying_amount_never_recharging_a_year() -> None:
  # The rows as split_asset_at_k3_transition writes them: openings stated the day before the transition.
  components = [
    {
      **row,
      "id": f"c-{index}",
      "acquisition_date": "2016-01-01",
      "depreciation_start_date": None,
      "opening_depreciation_date": "2025-12-31" if row["opening_accumulated_depreciation"] else None,
      "derecognised_at": None,
      "sort_order": index,
      "created_at": "2026-01-01T00:00:00Z",
    }
    for index, row in enumerate(transition_split_rows(FIGURES, BUILDING)[0])
  ]
  asset = {"acquisition_date": "2016-01-01", "k3_components": None, "components": components, "disposed_at": None}
  charged = compute_component_depreciation(asset, {"period_start": "2026-01-01", "period_end": "2026-12-31"}).per_component
  # Stomme: 600 000 over the 1 080 months left; tak: 180 000 over 360; mark none.
  assert [(charge.name, charge.amount) for charge in charged] == [("Stomme", 6_667), ("Tak", 6_000), ("Mark", 0)]
