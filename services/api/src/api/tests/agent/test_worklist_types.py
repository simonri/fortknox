"""The worklist's categories and row shapes (api.agent.worklist.types) against the web's copy of Accounted's
src/lib/worklist/types.ts, which is that file verbatim: both halves answer the same keys."""

import re
from pathlib import Path
from types import NoneType
from typing import Any, NotRequired, get_args, get_origin, is_typeddict

import pytest
from api.agent.worklist import types
from api.agent.worklist.types import NEEDS_DOC_SOURCE_TYPES, WORKLIST_CATEGORIES

WEB = re.sub(
  r"/\*.*?\*/|^\s*//[^\n]*",
  "",
  (Path(__file__).resolve().parents[6] / "apps/web/src/lib/worklist/types.ts").read_text(),
  flags=re.DOTALL | re.MULTILINE,
)
INTERFACES: dict[str, str] = dict(re.findall(r"export interface (\w+) \{\n(.*?)\n\}", WEB, flags=re.DOTALL))


def listed(name: str) -> tuple[str, ...]:
  found = re.search(rf"export const {name} = \[(.*?)\] as const", WEB, flags=re.DOTALL)
  assert found
  return tuple(re.findall(r'"(\w+)"', found[1]))


def literals(annotation: Any) -> set[str]:
  """Every string a field may hold, through Optional and NotRequired; empty for a plain str."""
  if get_origin(annotation) is None:
    return set()
  return {value for arg in get_args(annotation) for value in ([arg] if isinstance(arg, str) else literals(arg))}


def may_be_none(annotation: Any) -> bool:
  if get_origin(annotation) is NotRequired:
    [annotation] = get_args(annotation)
  return NoneType in get_args(annotation)


def test_the_categories_are_accounteds_in_order() -> None:
  assert len(WORKLIST_CATEGORIES) == 32
  assert listed("WORKLIST_CATEGORIES") == WORKLIST_CATEGORIES


def test_the_source_types_that_need_an_underlag_are_accounteds_in_order() -> None:
  assert listed("NEEDS_DOC_SOURCE_TYPES") == NEEDS_DOC_SOURCE_TYPES


def test_every_row_shape_of_the_web_is_here() -> None:
  assert len(INTERFACES) == 13
  assert {name for name in INTERFACES if not is_typeddict(getattr(types, name, None))} == set()


@pytest.mark.parametrize("name", INTERFACES)
def test_a_row_has_the_keys_and_the_values_the_web_reads(name: str) -> None:
  fields = re.findall(r"^  (\w+)(\??): (.*);$", INTERFACES[name], flags=re.MULTILINE)
  shape = getattr(types, name)
  assert {field for field, optional, _ in fields if not optional} == shape.__required_keys__
  assert {field for field, optional, _ in fields if optional} == shape.__optional_keys__
  for field, _, declared in fields:
    annotation = shape.__annotations__[field]
    assert set(re.findall(r'"(\w+)"', declared)) == literals(annotation), field
    assert ("null" in declared) == may_be_none(annotation), field
