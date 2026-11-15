"""RULINGS 2026-11-15 ruling 1's parity pin for platform.api.04's stub classes: the typed bookkeeping errors in
api.bookkeeping.service (lib/bookkeeping/errors.ts) and ledger's DimensionValidationError/MandatoryDimensionMissingError
in api.dimensions.service (lib/bookkeeping/dimension-errors.ts), against Node (stub_error_classes and
stub_bookkeeping_database_error_code .expected.json.gz, recorded by docs/port/tools/parity/record_platform_errors.py
from bookkeeping_errors_oracle.ts).

For every Error subclass errors.ts exports, Node recorded `name`, `code`, Object.keys of an instance (what
getErrorMessage spreads into details) and isBookkeepingError. Here:
- every class isBookkeepingError accepts has a stub of the same name, with that `code`, `FIELDS` equal to its keys
  without code/name (in order), and constructor parameters that are those fields in snake_case;
- is_bookkeeping_error accepts exactly those classes: run on an instance made without the stub's raising __init__,
  it pins the isinstance list both ways;
- BookkeepingDatabaseError's code for a PT409 cause is conflict_code(cause), else BOOKKEEPING_DATABASE_ERROR.
"""

import inspect
import re

from api.bookkeeping import service as bookkeeping
from api.common.structured_errors import conflict_code
from api.dimensions import service as dimensions
from api.tests.parity.conftest import load_parity


def _stub(name: str) -> type[Exception] | None:
  return getattr(bookkeeping, name, None) or getattr(dimensions, name, None)


def _camel(snake: str) -> str:
  return re.sub(r"_([a-z])", lambda m: m.group(1).upper(), snake)


def _records() -> list[dict]:
  fixture = load_parity("platform/stub_error_classes.expected.json.gz")
  (case,) = fixture.cases
  return case.result


def test_every_bookkeeping_error_class_is_stubbed_with_the_ts_code_and_fields() -> None:
  records = _records()
  members = [r for r in records if r["isBookkeepingError"]]
  assert len(members) == 23
  for record in members:
    cls = _stub(record["className"])
    assert cls is not None, record["className"]
    assert cls.__name__ == record["name"] == record["className"]
    assert cls.code == record["code"], record["className"]
    fields = tuple(k for k in record["keys"] if k not in ("code", "name"))
    assert cls.FIELDS == fields, record["className"]  # type: ignore[attr-defined]
    params = [p for p in inspect.signature(cls.__init__).parameters if p != "self"]
    assert tuple(_camel(p) for p in params) == fields, record["className"]


def test_is_bookkeeping_error_accepts_exactly_the_ts_classes() -> None:
  for record in _records():
    cls = _stub(record["className"])
    if cls is None:
      # Not stubbed (AssetOpeningChangedError, AssetDepreciationRefusedError): isBookkeepingError rejects them too.
      assert record["isBookkeepingError"] is False, record["className"]
      continue
    instance = cls.__new__(cls)
    assert bookkeeping.is_bookkeeping_error(instance) is record["isBookkeepingError"], record["className"]
  assert bookkeeping.is_bookkeeping_error(Exception("plain")) is False


def test_bookkeeping_database_error_code_matches_ts() -> None:
  fixture = load_parity("platform/stub_bookkeeping_database_error_code.expected.json.gz")
  assert len(fixture.cases) == 24
  for case in fixture.cases:
    cause, pg_code = case.args
    expected = conflict_code(cause) if pg_code == "PT409" else bookkeeping.BookkeepingDatabaseError.code
    assert expected == case.result, case.args
