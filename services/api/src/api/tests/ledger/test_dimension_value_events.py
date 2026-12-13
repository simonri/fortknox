"""Port of src/lib/dimensions/__tests__/value-events.test.ts (5): which change is which dimension_value.* event, and the
payload each carries (api.dimensions.value_events, ported early by ledger.delta.01)."""

from uuid import uuid4

import pytest
from api.dimensions.value_events import dimension_value_event_types, dimension_value_snapshot, emit_dimension_value_events, emit_dimension_values_created
from api.events.bus import event_bus
from api.events.types import CoreEvent

VAL_1 = str(uuid4())
DIM_6 = str(uuid4())
COMPANY = str(uuid4())
USER = str(uuid4())
ROW = {
  "id": VAL_1,
  "dimension_id": DIM_6,
  "code": "P1042",
  "name": "Villa Almgren tak",
  "is_active": True,
  "start_date": "2026-03-01",
  "end_date": None,
}
PROJEKT = {"sie_dim_no": 6, "name": "Projekt"}


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[CoreEvent]:
  events: list[CoreEvent] = []

  async def emit(ev: CoreEvent, *, session: object) -> None:
    events.append(ev)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


class TestDimensionValueEventTypes:
  def test_a_new_value_is_created_also_when_it_is_created_archived(self) -> None:
    assert dimension_value_event_types(None, {"name": "A", "is_active": True}) == ["dimension_value.created"]
    assert dimension_value_event_types(None, {"name": "A", "is_active": False}) == ["dimension_value.created"]

  def test_names_each_kind_of_change_once_a_rename_before_a_status_change(self) -> None:
    a_on, a_off = {"name": "A", "is_active": True}, {"name": "A", "is_active": False}
    assert dimension_value_event_types(a_on, {"name": "B", "is_active": True}) == ["dimension_value.renamed"]
    assert dimension_value_event_types(a_on, a_off) == ["dimension_value.archived"]
    assert dimension_value_event_types(a_off, a_on) == ["dimension_value.unarchived"]
    assert dimension_value_event_types(a_on, {"name": "B", "is_active": False}) == ["dimension_value.renamed", "dimension_value.archived"]

  def test_a_change_of_dates_alone_or_nothing_at_all_emits_nothing(self) -> None:
    assert dimension_value_event_types({"name": "A", "is_active": True}, {"name": "A", "is_active": True}) == []


@pytest.mark.asyncio
class TestEmitDimensionValueEvents:
  async def test_carries_the_value_with_its_dimension_and_the_old_name_on_a_rename_only(self, seen: list[CoreEvent]) -> None:
    after = dimension_value_snapshot({**ROW, "name": "Villa Almgren tak och fasad", "is_active": False}, PROJEKT)
    await emit_dimension_value_events(None, company_id=COMPANY, user_id=USER, before={"name": "Villa Almgren tak", "is_active": True}, after=after)
    assert [e.type for e in seen] == ["dimension_value.renamed", "dimension_value.archived"]
    assert seen[0].payload.model_dump(by_alias=True) == {
      "dimensionValue": {
        "id": VAL_1,
        "dimension_id": DIM_6,
        "sie_dim_no": 6,
        "dimension_name": "Projekt",
        "code": "P1042",
        "name": "Villa Almgren tak och fasad",
        "is_active": False,
        "start_date": "2026-03-01",
        "end_date": None,
      },
      "previousName": "Villa Almgren tak",
      "userId": USER,
      "companyId": COMPANY,
    }
    assert seen[1].payload.previous_name is None

  async def test_a_bulk_door_announces_every_created_value(self, seen: list[CoreEvent]) -> None:
    values = [dimension_value_snapshot({**ROW, "id": str(uuid4()), "code": f"P{i}", "name": f"P{i}", "is_active": False}, PROJEKT) for i in range(19)]
    await emit_dimension_values_created(None, company_id=COMPANY, user_id=USER, values=values)
    assert len(seen) == 19
    assert len({e.payload.dimension_value.id for e in seen}) == 19
    assert all(e.type == "dimension_value.created" and e.payload.previous_name is None for e in seen)
