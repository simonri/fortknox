"""Shared fixtures of the calculation-engine test ports (calculation-engine.test.ts, benefit-payment.test.ts): the 2026
PayrollConfig both TS files spell out, their vi.mock of ../personnummer, and vitest's toBeCloseTo and toMatchObject."""

import re
from typing import Any

import pytest
from api.salary import calculation_engine

CONFIG_2026: dict[str, Any] = {
  "configYear": 2026,
  "avgifterTotal": 0.3142,
  "avgifterAlderspension": 0.1021,
  "avgifterSjukforsakring": 0.0355,
  "avgifterForaldraforsakring": 0.0200,
  "avgifterEfterlevandepension": 0.0030,
  "avgifterArbetsmarknad": 0.0264,
  "avgifterArbetsskada": 0.0010,
  "avgifterAllmanLoneavgift": 0.1262,
  "avgifterReduced65plus": 0.1021,
  "avgifterYouthRate": 0.2081,
  "avgifterYouthSalaryCap": 25000,
  "avgifterVaxaStodRate": 0.1021,
  "avgifterVaxaStodCap": 35000,
  "avgifterMinimumAnnual": 1000,
  "egenavgifterTotal": 0.2897,
  "slpRate": 0.2426,
  "prisbasbelopp": 59200,
  "inkomstbasbelopp": 83400,
  "maxPgi": 625500,
  "sgiCeiling": 592000,
  "statligSkattBrytpunkt": 660400,
  "traktamenteHeldag": 300,
  "traktamenteHalvdag": 150,
  "traktamenteNatt": 150,
  "milersattningEgenBil": 25,
  "milersattningFormansbilFossil": 12,
  "milersattningFormansbilEl": 9.50,
  "kostformanHeldag": 310,
  "kostformanLunch": 124,
  "kostformanFrukost": 62,
  "friskvardCap": 5000,
  "bilformanSlr": 0.0255,
  "sjuklonRate": 0.80,
  "karensavdragFactor": 0.20,
  "maxKarensavdragPerYear": 10,
  "reducedAvgiftAge": 67,
}

_ALIASES = {"mock_old_person": "193501011234", "mock_young_person": "200301011234", "mock_senior_person": "195801011234"}


def mock_decrypt_personnummer(encrypted: str) -> str:
  """calculation-engine.test.ts's decryptPersonnummer mock: fixed aliases, 'mock_born_YYYY' as a Jan-1 birth in YYYY,
  'mock_unreadable' as a value the key cannot open, otherwise born 1990."""
  if encrypted == "mock_unreadable":
    raise ValueError("Unsupported state or unable to authenticate data")
  if encrypted in _ALIASES:
    return _ALIASES[encrypted]
  m = re.fullmatch(r"mock_born_(\d{4})", encrypted)
  if m:
    return f"{m.group(1)}01011234"
  return "199001011234"


def mock_age_at_year_start(pnr: str, year: int) -> int:
  """Birth-year based, as the real implementation: the age attained by Dec 31 of the prior year."""
  return year - 1 - int(pnr[:4])


def mock_personnummer(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(calculation_engine, "decrypt_personnummer", mock_decrypt_personnummer)
  monkeypatch.setattr(calculation_engine, "calculate_age_at_year_start", mock_age_at_year_start)


def close_to(actual: float, expected: float, digits: int = 2) -> bool:
  """vitest's toBeCloseTo: |actual - expected| < 10^-digits / 2."""
  return abs(actual - expected) < 10**-digits / 2


def matches(actual: Any, expected: Any) -> bool:
  """vitest's toMatchObject: every key of `expected` present in `actual` with a recursively matching value."""
  if isinstance(expected, dict):
    return isinstance(actual, dict) and all(k in actual and matches(actual[k], v) for k, v in expected.items())
  return actual == expected


def find_step(steps: list[dict[str, Any]], predicate: Any) -> dict[str, Any] | None:
  return next((s for s in steps if predicate(s)), None)
