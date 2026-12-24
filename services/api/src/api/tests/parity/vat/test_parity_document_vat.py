"""Parity of api.vat.document_vat with Accounted's src/lib/vat/document-vat.ts (recorded by
docs/port/tools/parity/record_vat_document_vat.py): the VAT per line and per rate, every mismatch reason with its
figures, and the fallback for lines that cannot take the spread."""

from collections.abc import Mapping, Sequence
from typing import Any

from api.money import from_double
from api.vat.document_vat import allocate_document_vat, stated_vat_tolerance


def _exact(value: Any) -> Any:
  return from_double(value) if isinstance(value, float) else value


def _allocate(lines: Sequence[Mapping[str, Any]], stated: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
  result = allocate_document_vat(lines, stated)
  if not result.ok:
    assert result.details is not None
    return {"ok": False, "code": result.code, "details": {key: _exact(value) for key, value in result.details.items()}}
  by_rate = [{key: _exact(value) for key, value in rate.items()} for rate in result.by_rate]
  return {"ok": True, "lineVat": [_exact(vat) for vat in result.line_vat], "byRate": by_rate}


def test_allocate_document_vat_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_allocate, parity_fixture("vat/allocate_document_vat.expected.json.gz"))


def test_stated_vat_tolerance_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(lambda lines: from_double(stated_vat_tolerance(lines)), parity_fixture("vat/stated_vat_tolerance.expected.json.gz"))
