"""RULINGS 2026-11-15 ruling 1's parity pin for the stub classes of the typed bookkeeping errors in
api.bookkeeping.service (lib/bookkeeping/errors.ts: platform.api.04's classes and the ones platform.delta.05 stubbed at
the f55bc8614 pin) and ledger's DimensionValidationError/MandatoryDimensionMissingError in api.dimensions.service
(lib/bookkeeping/dimension-errors.ts), against Node (stub_error_classes, stub_bookkeeping_database_error_code and
stub_deferral_period_past .expected.json.gz, recorded by docs/port/tools/parity/record_platform_errors.py from
bookkeeping_errors_oracle.ts).

For every Error subclass errors.ts exports, Node recorded `name`, `code`, Object.keys of an instance (what
getErrorMessage spreads into details) and isBookkeepingError. Here:
- every Python class of a recorded name has that `code` and `FIELDS` equal to its keys without code/name (in order);
  a ported class takes those fields in snake_case, a stub (_BookkeepingErrorStub) raises PortStub when constructed;
- every class isBookkeepingError accepts has a Python class, except the ones listed in NOT_STUBBED that
  bookkeeping.delta.20 brings, and every stub class is a recorded one;
- is_bookkeeping_error agrees with isBookkeepingError per class: run on an instance made without the raising
  __init__. The stubs are not in its isinstance list until bookkeeping ports them (behind_pin on errors.ts);
- DeferralPeriodPastError's per-direction code, and the details deferralPeriodPastDetails returns;
- BookkeepingDatabaseError's code for a PT409 cause is conflict_code(cause), else BOOKKEEPING_DATABASE_ERROR.
"""

import inspect
import re

import pytest
from api.bookkeeping import service as bookkeeping
from api.common.port_stub import PortStub
from api.common.structured_errors import conflict_code
from api.dimensions import service as dimensions
from api.tests.parity.conftest import load_parity
from api.tests.port_manifest import behind_pin

# Accepted by isBookkeepingError at the pin with no Fortknox class yet: bookkeeping.delta.20 adds them.
NOT_STUBBED = frozenset(
  {
    "SupplierInvoiceRegistrationHasPaymentsError",
    "IssuedInvoiceStornoError",
    "BookedSalaryRunStornoError",
    "WithdrawnInvoiceStornoError",
    "SupplierInvoiceRegistrationCreditedError",
    "RegisteredExpenseClaimStornoError",
    "PaidExpenseClaimStornoError",
    "CutoffCarryCorrectionRefusedError",
    "SIESourceVoucherTakenError",
  }
)

STUBS_BEHIND_PIN = behind_pin(
  "files",
  "src/lib/bookkeeping/errors.ts",
  "is_bookkeeping_error accepts the stubbed classes once bookkeeping ports them (bookkeeping.delta.20)",
)


def _stub(name: str) -> type[Exception] | None:
  return getattr(bookkeeping, name, None) or getattr(dimensions, name, None)


def _is_stub(cls: type[Exception]) -> bool:
  return issubclass(cls, bookkeeping._BookkeepingErrorStub)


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
    else:
      assert cls.code == record["code"], record["className"]  # type: ignore[attr-defined]
    if _is_stub(cls):
      with pytest.raises(PortStub, match=f"src/lib/bookkeeping/errors.ts:{record['className']}"):
        cls()
    else:
      params = [p for p in inspect.signature(cls.__init__).parameters if p != "self"]
      assert tuple(_camel(p) for p in params) == _fields(record), record["className"]
  # 44 before bookkeeping.delta.20 part 1 ported CutoffCarryReversalDateError and KontantmetodCarryHasSettlementsError.
  assert pinned == 46


def test_every_bookkeeping_error_class_has_a_python_class_or_waits_for_bookkeeping() -> None:
  records = _records()
  missing = {r["className"] for r in records if r["isBookkeepingError"] and _stub(r["className"]) is None}
  assert missing == NOT_STUBBED
  recorded = {r["className"] for r in records}
  stubs = {name for name, value in vars(bookkeeping).items() if isinstance(value, type) and value is not bookkeeping._BookkeepingErrorStub and _is_stub(value)}
  # 19 stubbed by platform.delta.05; bookkeeping.delta.20 part 1 ported the seven that engine.ts and its hooks raise.
  assert len(stubs) == 12
  assert stubs <= recorded


def _membership_cases() -> list[object]:
  cases: list[object] = []
  for record in _records():
    cls = _stub(record["className"])
    if cls is None:
      continue
    marks = [STUBS_BEHIND_PIN] if _is_stub(cls) else []
    cases.append(pytest.param(cls, record["isBookkeepingError"], id=record["className"], marks=marks))
  return cases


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
  with pytest.raises(PortStub, match="deferralPeriodPastDetails"):
    bookkeeping.deferral_period_past_details(cls.__new__(cls))


def test_bookkeeping_database_error_code_matches_ts() -> None:
  fixture = load_parity("platform/stub_bookkeeping_database_error_code.expected.json.gz")
  assert len(fixture.cases) == 24
  for case in fixture.cases:
    cause, pg_code = case.args
    expected = conflict_code(cause) if pg_code == "PT409" else bookkeeping.BookkeepingDatabaseError.code
    assert expected == case.result, case.args
