"""Golden parity against Accounted (PLAN §6.2).

`docs/port/tools/parity/run.mjs` records what an Accounted TS function returns for every case of a fixture into
`<module>/<name>.expected.json[.gz]` next to this file. A parity test loads that file and checks the Python port
returns the same value for the same args, exactly:

  def test_round_ore(parity_fixture, assert_parity):
    assert_parity(round_ore, parity_fixture("money/round_ore.expected.json.gz"))

Numbers come back as Decimal (ints as int), compared by value with nothing tolerated: no float tolerance, no
rounding, and a float from the port is itself a mismatch (money is Decimal end to end). The tags run.mjs writes are
decoded as:

  {"$num": "-0" | "NaN" | "Infinity" | "-Infinity"}  Decimal("-0"), Decimal("NaN"), ...; zero's sign is compared
  {"$date": iso}                                      aware UTC datetime; a port may return a date for a midnight
  {"$bigint": digits}                                 int
  {"$decimal": digits}                                Decimal
  {"$undefined": true}                                UNDEFINED: the port may return None or leave the key out
  {"$map": [[k, v]...]} / {"$set": [...]}             dict / set
  {"$throws": {"name", "message"}}                    Throws: the port must raise (any Exception)

These tests are pure: they never touch Postgres, so the session database fixture is replaced with a no-op here.
"""

import dataclasses
import gzip
import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

PARITY_DIR = Path(__file__).parent


class _Undefined:
  def __repr__(self) -> str:
    return "UNDEFINED"


UNDEFINED = _Undefined()
"""JS `undefined`, kept apart from `null` (None) in what was recorded."""


@dataclass(frozen=True)
class Throws:
  """The TS function threw for this case."""

  name: str
  message: str


@dataclass(frozen=True)
class ParityCase:
  args: list[Any]
  result: Any


@dataclass(frozen=True)
class ParityFixture:
  path: Path
  module: str
  export: str
  source_rev: str | None
  cases: list[ParityCase]


def _decode_tag(obj: dict[str, Any]) -> Any:
  if len(obj) != 1:
    return obj
  ((tag, value),) = obj.items()
  match tag:
    case "$num":
      return Decimal(value)
    case "$date":
      return datetime.fromisoformat(value).astimezone(UTC) if value != "Invalid Date" else None
    case "$bigint":
      return int(value)
    case "$decimal":
      return Decimal(value)
    case "$undefined":
      return UNDEFINED
    case "$map":
      return {k: v for k, v in value}
    case "$set":
      return set(value)
    case "$throws":
      return Throws(name=value["name"], message=value["message"])
  return obj


def load_parity(path: str | Path) -> ParityFixture:
  """Read a recorded fixture: a path relative to `api/tests/parity/`, or absolute. `.gz` files are gunzipped."""
  p = Path(path)
  if not p.is_absolute():
    p = PARITY_DIR / p
  raw = p.read_bytes()
  if p.suffix == ".gz":
    raw = gzip.decompress(raw)
  # parse_float=Decimal keeps each number's exact digits: JS wrote the shortest round-trip form of its double.
  data = json.loads(raw, parse_float=Decimal, object_hook=_decode_tag)
  cases = [ParityCase(args=c["args"], result=c["result"]) for c in data["cases"]]
  return ParityFixture(path=p, module=data.get("module", ""), export=data.get("export", ""), source_rev=data.get("source_rev"), cases=cases)


def _plain(value: Any) -> Any:
  """A port's result as plain data: pydantic models and dataclasses become dicts, tuples lists."""
  if hasattr(value, "model_dump"):
    return value.model_dump()
  if dataclasses.is_dataclass(value) and not isinstance(value, type):
    return dataclasses.asdict(value)
  if isinstance(value, tuple):
    return list(value)
  return value


def _is_number(v: Any) -> bool:
  return isinstance(v, Decimal | int) and not isinstance(v, bool)


def parity_diff(actual: Any, expected: Any, where: str = "result", *, signed_zero: bool = True) -> list[str]:
  """Every difference between a port's value and the recorded one, as `<path>: <why>` lines (empty when equal)."""
  actual = _plain(actual)
  if isinstance(actual, float):
    return [f"{where}: the port returned float {actual!r}; money and numbers are Decimal"]

  if _is_number(expected):
    if not _is_number(actual):
      return [f"{where}: expected number {expected}, got {type(actual).__name__} {actual!r}"]
    a, e = Decimal(actual), Decimal(expected)
    if e.is_nan() or a.is_nan():
      return [] if e.is_nan() and a.is_nan() else [f"{where}: expected {e}, got {a}"]
    if a != e:
      return [f"{where}: expected {e}, got {a}"]
    if signed_zero and e == 0 and a.is_signed() != e.is_signed():
      return [f"{where}: expected {'-0' if e.is_signed() else '0'}, got {'-0' if a.is_signed() else '0'} (signed zero)"]
    return []

  if isinstance(expected, datetime):
    if isinstance(actual, datetime):
      return [] if actual == expected else [f"{where}: expected {expected.isoformat()}, got {actual.isoformat()}"]
    if isinstance(actual, date) and expected == datetime(actual.year, actual.month, actual.day, tzinfo=UTC):
      return []
    return [f"{where}: expected datetime {expected.isoformat()}, got {actual!r}"]

  if expected is UNDEFINED:
    return [] if actual is None or actual is UNDEFINED else [f"{where}: expected undefined, got {actual!r}"]

  if isinstance(expected, Mapping):
    if not isinstance(actual, Mapping):
      return [f"{where}: expected an object, got {type(actual).__name__} {actual!r}"]
    out: list[str] = []
    for key, e in expected.items():
      if key not in actual:
        if e is not UNDEFINED:
          out.append(f"{where}.{key}: missing")
        continue
      out += parity_diff(actual[key], e, f"{where}.{key}", signed_zero=signed_zero)
    out += [f"{where}.{key}: not in the recording" for key in actual if key not in expected]
    return out

  if isinstance(expected, set):
    return [] if isinstance(actual, set | frozenset) and actual == expected else [f"{where}: expected set {expected!r}, got {actual!r}"]

  if isinstance(expected, list):
    if not isinstance(actual, Sequence) or isinstance(actual, str):
      return [f"{where}: expected a list, got {type(actual).__name__} {actual!r}"]
    if len(actual) != len(expected):
      return [f"{where}: expected {len(expected)} items, got {len(actual)}"]
    out = []
    for i, (a, e) in enumerate(zip(actual, expected, strict=True)):
      out += parity_diff(a, e, f"{where}[{i}]", signed_zero=signed_zero)
    return out

  # str, bool, None: equal and of the same type (True is not 1).
  if type(actual) is not type(expected) or actual != expected:
    return [f"{where}: expected {expected!r}, got {actual!r}"]
  return []


def _check_parity(
  fn: Callable[..., Any],
  fixture: ParityFixture,
  *,
  args: Callable[[list[Any]], Sequence[Any]] | None = None,
  signed_zero: bool = True,
  max_report: int = 20,
) -> None:
  """Call `fn(*case.args)` for every recorded case and fail with the first `max_report` differences.

  `args` maps a case's recorded args onto the Python signature where they differ (an options object to kwargs...).
  """
  failures: list[str] = []
  failed = 0
  for i, case in enumerate(fixture.cases):
    call_args = list(args(case.args) if args else case.args)
    if isinstance(case.result, Throws):
      try:
        got = fn(*call_args)
      except Exception:
        continue
      diffs = [f"result: expected a raise ({case.result.name}: {case.result.message}), got {got!r}"]
    else:
      try:
        diffs = parity_diff(fn(*call_args), case.result, signed_zero=signed_zero)
      except Exception as exc:
        diffs = [f"raised {type(exc).__name__}: {exc}"]
    if diffs:
      failed += 1
      if len(failures) < max_report:
        failures.append(f"case {i} args={case.args!r}: " + "; ".join(diffs))
  if failed:
    pytest.fail(
      f"{failed} of {len(fixture.cases)} cases differ from {fixture.module}#{fixture.export} ({fixture.path.name}):\n" + "\n".join(failures),
      pytrace=False,
    )


@pytest.fixture
def parity_fixture() -> Callable[[str | Path], ParityFixture]:
  """`parity_fixture("money/js_round2.expected.json.gz")` loads a recorded fixture."""
  return load_parity


@pytest.fixture
def assert_parity() -> Callable[..., None]:
  """`assert_parity(fn, fixture, args=None, signed_zero=True, max_report=20)`: every case equal, or fail."""
  return _check_parity


@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def initialize_test_database() -> AsyncIterator[None]:
  """Parity tests are pure functions: no test database for them."""
  yield
