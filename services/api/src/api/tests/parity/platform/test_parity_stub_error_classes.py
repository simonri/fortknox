"""RULINGS 2026-11-15 ruling 1's parity pin for the stub classes of the typed bookkeeping errors in
api.bookkeeping.service (lib/bookkeeping/errors.ts: platform.api.04's classes and the ones platform.delta.05 stubbed at
the f55bc8614 pin) and ledger's DimensionValidationError/MandatoryDimensionMissingError in api.dimensions.service
(lib/bookkeeping/dimension-errors.ts), against Node (stub_error_classes, stub_bookkeeping_database_error_code and
stub_deferral_period_past .expected.json.gz, recorded by docs/port/tools/parity/record_platform_errors.py from
bookkeeping_errors_oracle.ts).

For every Error subclass errors.ts exports, Node recorded `name`, `code`, Object.keys of an instance (what
getErrorMessage spreads into details) and isBookkeepingError. Here:
- every Python class of a recorded name has that `code` and `FIELDS` equal to its keys without code/name (in order),
  and takes those fields in snake_case (CONSTRUCTOR_PARAMS lists the classes whose TS constructor takes other
  arguments);
- every recorded class has a Python class (bookkeeping.delta.20 ported the last of the stubs);
- is_bookkeeping_error agrees with isBookkeepingError per class, on an instance made without __init__;
- DeferralPeriodPastError's per-direction code, and the details deferralPeriodPastDetails returns;
- BookkeepingDatabaseError's code for a PT409 cause is conflict_code(cause), else BOOKKEEPING_DATABASE_ERROR.
"""

import inspect
import re

import pytest
from api.bookkeeping import service as bookkeeping
from api.common.structured_errors import conflict_code
from api.dimensions import service as dimensions
from api.tests.parity.conftest import load_parity

# The classes whose TS constructor takes arguments other than its own keys: a Swedish message, a reason that becomes
# the code, a cause the base class stores.
CONSTRUCTOR_PARAMS = {
  "AssetComponentRefusedError": ("reason",),
  "K3TransitionInvalidError": ("message",),
  "ImportVatWithoutBaseError": ("importVatAccounts", "messageSv"),
  "CorrectionBankAccountChangedError": ("bankAccount", "movedTo", "messageSv"),
  "SIESourceVoucherTakenError": ("cause", "voucherRef"),
}


def _stub(name: str) -> type[Exception] | None:
  return getattr(bookkeeping, name, None) or getattr(dimensions, name, None)


def _camel(snake: str) -> str:
  return re.sub(r"_([a-z])", lambda m: m.group(1).upper(), snake)


def _records() -> list[dict]:
  fixture = load_parity("platform/stub_error_classes.expected.json.gz")
  (case,) = fixture.cases
  return case.result


def _fields(record: dict) -> tuple[str, ...]:
  return tuple(k for k in record["keys"] if k not in ("code", "name"))


def test_every_python_class_carries_the_ts_code_and_fields() -> None:
  pinned = 0
  for record in _records():
    cls = _stub(record["className"])
    if cls is None:
      continue
    pinned += 1
    assert cls.__name__ == record["name"] == record["className"]
    assert cls.FIELDS == _fields(record), record["className"]  # type: ignore[attr-defined]
    if cls is bookkeeping.DeferralPeriodPastError:
      assert cls.CODES["expense"] == record["code"]
    elif cls is bookkeeping.AssetComponentRefusedError:
      # Its code is the reason it was built with (the sample's ASSET_LAST_COMPONENT).
      assert cls(record["code"]).code == record["code"]
    else:
      assert cls.code == record["code"], record["className"]  # type: ignore[attr-defined]
    params = [p for p in inspect.signature(cls.__init__).parameters if p != "self"]
    assert tuple(_camel(p) for p in params) == CONSTRUCTOR_PARAMS.get(record["className"], _fields(record)), record["className"]
  assert pinned == len(_records())


def test_every_recorded_class_has_a_python_class() -> None:
  assert [r["className"] for r in _records() if _stub(r["className"]) is None] == []


def _membership_cases() -> list[object]:
  return [pytest.param(_stub(r["className"]), r["isBookkeepingError"], id=r["className"]) for r in _records()]


@pytest.mark.parametrize(("cls", "accepted"), _membership_cases())
def test_is_bookkeeping_error_agrees_with_the_ts(cls: type[Exception], accepted: bool) -> None:
  instance = cls.__new__(cls)
  assert bookkeeping.is_bookkeeping_error(instance) is accepted


def test_is_bookkeeping_error_rejects_a_plain_exception() -> None:
  assert bookkeeping.is_bookkeeping_error(Exception("plain")) is False


def test_deferral_period_past_code_and_details_match_ts() -> None:
  fixture = load_parity("platform/stub_deferral_period_past.expected.json.gz")
  cls = bookkeeping.DeferralPeriodPastError
  assert [case.args for case in fixture.cases] == [["expense"], ["revenue"]]
  for case in fixture.cases:
    (direction,) = case.args
    assert cls.CODES[direction] == case.result["code"]
    assert cls.FIELDS == tuple(k for k in case.result["keys"] if k not in ("code", "name"))
    assert tuple(case.result["details"]) == tuple(f for f in cls.FIELDS if f != "direction")
    err = cls(direction, "2026-01-01", "2026-01-31", "2026-03-15", None, "2990" if direction == "expense" else "1790")
    assert err.code == case.result["code"]
    assert tuple(vars(err)) == tuple(case.result["keys"])
    assert tuple(bookkeeping.deferral_period_past_details(err)) == tuple(case.result["details"])


def test_bookkeeping_database_error_code_matches_ts() -> None:
  fixture = load_parity("platform/stub_bookkeeping_database_error_code.expected.json.gz")
  assert len(fixture.cases) == 24
  for case in fixture.cases:
    cause, pg_code = case.args
    expected = conflict_code(cause) if pg_code == "PT409" else bookkeeping.BookkeepingDatabaseError.code
    assert expected == case.result, case.args
