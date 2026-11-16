"""The default voucher series per source type (lib/bookkeeping/voucher-series-resolver.ts resolveDefaultSeriesForSource,
ported early by bookkeeping.api.01 for the engine; the rest of the file stays with bookkeeping.api.09)."""

import re
from collections.abc import Mapping
from typing import Any

_SERIES_LETTER = re.compile(r"[A-Z]")


def resolve_default_series_for_source(settings: Mapping[str, Any] | None, source_type: str) -> str:
  """company_settings.default_voucher_series_per_source_type[source_type] when it is a single capital letter, else
  'A'. Accepts the settings row (the column key present, even as null) or the bare map."""
  if not settings:
    return "A"
  map_candidate = settings["default_voucher_series_per_source_type"] if "default_voucher_series_per_source_type" in settings else settings
  if not map_candidate or not isinstance(map_candidate, Mapping):
    return "A"
  value = map_candidate.get(source_type)
  if isinstance(value, str) and _SERIES_LETTER.fullmatch(value):
    return value
  return "A"
