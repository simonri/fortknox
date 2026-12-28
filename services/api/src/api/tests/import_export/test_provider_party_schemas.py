"""Port of src/lib/providers/__tests__/provider-party-schemas.test.ts: every field a customer or supplier mapper reads must
exist in the record the provider publishes. A name the provider does not use reads as nothing, and the card quietly lacks
the value (crm#1436).

Each mapper runs on a record whose fields are all present, on one whose values are all absent (every fallback), and once per
value of every enum field (every branch). provider_party_schemas.json holds the providers' own OpenAPI documents; Briox and
Björn Lundén publish none."""

import json
from collections.abc import Callable, Iterator
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

type FieldSpec = str | dict[str, Any]
"""'string', 'number', 'boolean', {enum: [...]}, {array: spec} or {object: fields}."""
type Fields = dict[str, FieldSpec]

SCHEMAS: dict[str, Any] = json.loads((Path(__file__).parent / "provider_party_schemas.json").read_text())

NOT_IN_SCHEMA = {"fortnox": {"@LastModified"}, "wint": {"LastUpdated"}}
"""Read on purpose into updatedAt, which no importer uses."""

_SCALARS = {"string": "x", "number": 1, "boolean": True}
_ABSENT = object()


class _Record(dict[str, Any]):
  """A record of the schema that notes every key read that the schema lacks. It holds the fields that have a value."""

  def __init__(self, fields: Fields, prefix: str, unknown: set[str], empty: bool, choice: dict[str, str]) -> None:
    self._names, self._prefix, self._unknown = fields.keys(), prefix, unknown

    def sample(spec: FieldSpec, path: str) -> Any:
      if isinstance(spec, str):
        return _ABSENT if empty else _SCALARS[spec]
      if "enum" in spec:
        return _ABSENT if empty else choice.get(path, spec["enum"][0])
      if "array" in spec:
        return [item for item in [sample(spec["array"], f"{path}[]")] if item is not _ABSENT]
      return _Record(spec["object"], f"{path}.", unknown, empty, choice)

    values = {key: sample(spec, prefix + key) for key, spec in fields.items()}
    super().__init__({key: value for key, value in values.items() if value is not _ABSENT})

  def _note(self, key: Any) -> None:
    if key not in self._names:
      self._unknown.add(f"{self._prefix}{key}")

  def __getitem__(self, key: str) -> Any:
    self._note(key)
    return super().__getitem__(key)

  def __contains__(self, key: object) -> bool:
    self._note(key)
    return super().__contains__(key)

  def get(self, key: str, default: Any = None) -> Any:
    self._note(key)
    return super().get(key, default)


def _enum_paths(fields: Fields, prefix: str = "") -> Iterator[tuple[str, list[str]]]:
  for key, spec in fields.items():
    path = prefix + key
    while isinstance(spec, dict) and "array" in spec:
      spec, path = spec["array"], f"{path}[]"
    if isinstance(spec, dict) and "enum" in spec:
      yield path, spec["enum"]
    elif isinstance(spec, dict):
      yield from _enum_paths(spec["object"], f"{path}.")


def unknown_reads(mapper: Callable[[Any], Any], fields: Fields) -> list[str]:
  """The keys `mapper` reads that `fields` does not name, over every walk."""
  unknown: set[str] = set()
  choices = [{path: value} for path, values in _enum_paths(fields) for value in values]
  for empty, choice in [(False, {}), (True, {}), *((False, choice) for choice in choices)]:
    mapper(_Record(fields, "", unknown, empty, choice))
  return sorted(unknown)


def _case(provider: str, resource: str) -> Any:
  # Visma's and WINT's mappers are import_export.api.15's.
  marks = [pytest.mark.needs_stub(f"api.migration_providers.{provider}_mapper")] if provider in ("visma", "wint") else []
  return pytest.param(provider, resource, marks=marks)


@pytest.mark.parametrize(
  ("provider", "resource"),
  [
    _case("fortnox", "customers"),
    _case("fortnox", "suppliers"),
    _case("visma", "customers"),
    _case("visma", "suppliers"),
    _case("bokio", "customers"),
    _case("bokio", "suppliers"),
    _case("wint", "customers"),
  ],
)
def test_a_mapper_reads_only_fields_the_provider_publishes(provider: str, resource: str) -> None:
  mapper = getattr(import_module(f"api.migration_providers.{provider}_mapper"), f"map_{provider}_to_{resource[:-1]}")
  assert set(unknown_reads(mapper, SCHEMAS[provider][resource]["fields"])) <= NOT_IN_SCHEMA.get(provider, set())


class TestTheCheckItself:
  fields: Fields = {
    "Phone1": "string",
    "Kind": {"enum": ["company", "private"]},
    "Address": {"object": {"Street": "string"}},
    "Contacts": {"array": {"object": {"Mail": "string"}}},
  }

  def test_catches_a_field_the_provider_names_differently(self) -> None:
    assert unknown_reads(lambda raw: raw.get("Phone"), self.fields) == ["Phone"]

  def test_catches_a_fallback_the_provider_does_not_have(self) -> None:
    assert unknown_reads(lambda raw: raw.get("Phone1") or raw.get("Mobile"), self.fields) == ["Mobile"]

  def test_catches_a_field_read_only_behind_an_enum_branch(self) -> None:
    assert unknown_reads(lambda raw: raw.get("PersonalNumber" if raw.get("Kind") == "private" else "Phone1"), self.fields) == ["PersonalNumber"]

  def test_catches_a_nested_field_in_an_object_and_in_a_list(self) -> None:
    def mapper(raw: Any) -> list[Any]:
      [contact] = raw["Contacts"]
      return [raw["Address"].get("City"), contact.get("Email")]

    assert unknown_reads(mapper, self.fields) == ["Address.City", "Contacts[].Email"]

  def test_passes_a_mapper_that_reads_only_what_the_schema_names(self) -> None:
    assert unknown_reads(lambda raw: [raw.get("Phone1"), "Kind" in raw, {**raw}], self.fields) == []
