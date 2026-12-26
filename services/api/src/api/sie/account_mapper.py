"""Account mapping statistics (isLowConfidenceMapping and getMappingStats of src/lib/import/account-mapper.ts; the
suggestions and the rest of that file are import_export.api.06's).

A mapping is `{sourceAccount, sourceName, targetAccount, targetName, confidence, matchType, isOverride}`."""

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any


def is_low_confidence_mapping(mapping: Mapping[str, Any]) -> bool:
  """A mapped row a person should look at. One threshold for every step (#2539)."""
  return bool(mapping["targetAccount"]) and mapping["confidence"] < 0.7


def get_mapping_stats(mappings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  confidences = [float(mapping["confidence"]) for mapping in mappings if mapping["targetAccount"]]
  by_type = Counter(mapping["matchType"] for mapping in mappings)
  total = 0.0
  for confidence in confidences:
    total += confidence
  return {
    "total": len(mappings),
    "mapped": len(confidences),
    "unmapped": len(mappings) - len(confidences),
    "exact": by_type["exact"],
    "basRange": by_type["bas_range"],
    "name": by_type["name"],
    "class": by_type["class"],
    "manual": by_type["manual"],
    "lowConfidence": sum(map(is_low_confidence_mapping, mappings)),
    "averageConfidence": total / len(confidences) if confidences else 0,
  }
