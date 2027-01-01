"""The areas of work a knowledge section can serve (port of src/lib/agent-skills/areas.ts). An industry or company-form pack's
reference file declares `areas`; a curated flow declares the areas it works in. When the flow starts, the company's sections
whose areas meet the flow's are inlined; the rest of the pack stays loadable on demand."""

from typing import Any, Literal, TypeGuard, get_args

type Area = Literal["lopande", "moms", "lon", "fakturering", "bokslut"]

AREAS: tuple[Area, ...] = get_args(Area.__value__)


def is_area(value: Any) -> TypeGuard[Area]:
  return isinstance(value, str) and value in AREAS


def areas_of(trigger_signals: Any) -> list[Area]:
  """The areas an atom row carries in trigger_signals, ignoring anything malformed."""
  areas = trigger_signals.get("areas") if isinstance(trigger_signals, dict) else None
  return [area for area in areas if is_area(area)] if isinstance(areas, list) else []
