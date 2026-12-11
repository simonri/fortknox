"""src/types/index.ts and src/types/skatteverket.ts against the TS compiler (fixtures from
docs/port/tools/parity/record_platform_types.py): index.ts's runtime values in their TS order, and for every exported
type of both files the union's values, or the object type's keys with each key's optionality, nullability, kinds
(string, number, boolean, array, object, any) and literal values."""

import collections.abc
import json
import types
import typing
from decimal import Decimal
from types import ModuleType
from typing import Any, Literal, TypeAliasType, TypeVar, Union, get_args, get_origin

import api.common.shared_types as shared_types
import api.common.skatteverket_types as skatteverket_types
import pytest
from api.tests.port_manifest import behind_pin

# Keys whose type the port imports from another module's file still at the previous pin. The shape test leaves them
# out; their own test is expected to fail while the owner's delta chunk is open and must pass once it closes.
OWNER_BEHIND_PIN: dict[tuple[str, str], str] = {
  ("Invoice", "vat_treatment_override"): "src/lib/invoices/invoice-vat-override.ts",
  ("CreditNote", "vat_treatment_override"): "src/lib/invoices/invoice-vat-override.ts",
}

# The fixture was recorded at the previous pin (b0b481b9d); tenancy.delta.07 brought CompanyRole (invoicer) and
# CompanyMember to the f55bc8614 pin. platform re-records it at its delta (FOLLOWUPS).
STALE_PIN = "platform fixture recorded at b0b481b9d; tenancy is at the f55bc8614 pin until platform re-records it"


def _flatten(tp: Any) -> list[Any]:
  if isinstance(tp, TypeAliasType):
    return _flatten(tp.__value__)
  origin = get_origin(tp)
  if isinstance(origin, TypeAliasType):
    return _flatten(origin.__value__)
  if origin in (Union, types.UnionType):
    return [p for arg in get_args(tp) for p in _flatten(arg)]
  return [tp]


def _describe(tp: Any) -> dict[str, Any]:
  kinds: set[str] = set()
  literals: set[str] = set()
  nullable = False
  for part in _flatten(tp):
    origin = get_origin(part)
    if part is None or part is type(None):
      nullable = True
    elif origin is Literal:
      literals.update(json.dumps(v) for v in get_args(part))
    elif part is str:
      kinds.add("string")
    elif part in (int, Decimal, float):
      kinds.add("number")
    elif part is bool:
      kinds.add("boolean")
    elif part is Any or isinstance(part, TypeVar):
      kinds.add("any")
    elif origin in (list, tuple) or part in (list, tuple):
      kinds.add("array")
    elif origin in (dict, collections.abc.Callable) or typing.is_typeddict(origin or part):
      kinds.add("object")
    else:
      kinds.add(f"other:{part!r}")
  return {"kinds": sorted(kinds), "literals": sorted(literals), "nullable": nullable}


def _shape(obj: Any, module: ModuleType = shared_types) -> dict[str, Any]:
  if isinstance(obj, TypeAliasType) and typing.is_typeddict(obj.__value__):
    obj = obj.__value__
  if typing.is_typeddict(obj):
    hints = typing.get_type_hints(obj, vars(module))
    return {"props": {k: {"optional": k in obj.__optional_keys__, **_describe(hint)} for k, hint in hints.items()}}
  return _describe(obj)


def _expected_shapes(parity_fixture) -> dict[str, Any]:
  return parity_fixture("platform/shared_types_shapes.expected.json.gz").cases[0].result


def test_runtime_values_match_the_ts(parity_fixture) -> None:
  expected = parity_fixture("platform/shared_types_values.expected.json.gz").cases[0].result
  ported = {
    "CARD_ISSUERS": list(shared_types.CARD_ISSUERS),
    "COMPANY_MIGRATION_RESET_COUNT_KEYS": list(shared_types.COMPANY_MIGRATION_RESET_COUNT_KEYS),
    "CURRENCIES": list(shared_types.CURRENCIES),
    "FOREIGN_CURRENCIES": list(shared_types.FOREIGN_CURRENCIES),
    "INVOICE_QR_MODES": list(shared_types.INVOICE_QR_MODES),
    "SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS": list(shared_types.SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS),
    "TRANSACTION_FALLBACK_DESCRIPTION": shared_types.TRANSACTION_FALLBACK_DESCRIPTION,
    "TRANSACTION_METHODS": list(shared_types.TRANSACTION_METHODS),
    # Entries: the label map's key order is the rutor order the VAT pages print.
    "VAT_RUTA_LABELS": [list(entry) for entry in shared_types.VAT_RUTA_LABELS.items()],
  }
  assert ported == expected


def test_every_ts_type_is_exported(parity_fixture) -> None:
  missing = sorted(name for name in _expected_shapes(parity_fixture) if not hasattr(shared_types, name))
  assert missing == []


def _without_owner_keys(name: str, shape: dict[str, Any]) -> dict[str, Any]:
  if "props" not in shape:
    return shape
  return {"props": {k: v for k, v in shape["props"].items() if (name, k) not in OWNER_BEHIND_PIN}}


def test_type_shapes_match_the_ts(parity_fixture) -> None:
  expected = _expected_shapes(parity_fixture)
  wrong = {
    name: (got, want)
    for name, want in expected.items()
    if (got := _without_owner_keys(name, _shape(getattr(shared_types, name)))) != _without_owner_keys(name, want)
  }
  assert wrong == {}


@pytest.mark.parametrize(
  ("name", "key"),
  [pytest.param(name, key, marks=behind_pin("files", owner, f"{name}.{key} reads the owner's type")) for (name, key), owner in OWNER_BEHIND_PIN.items()],
)
def test_owner_typed_keys_match_the_ts(parity_fixture, name: str, key: str) -> None:
  want = _expected_shapes(parity_fixture)[name]["props"][key]
  assert _shape(getattr(shared_types, name))["props"][key] == want


@pytest.mark.parametrize(
  "name",
  ["CARD_ISSUERS", "COMPANY_MIGRATION_RESET_COUNT_KEYS", "CURRENCIES", "INVOICE_QR_MODES", "SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS", "TRANSACTION_METHODS"],
)
def test_const_tuples_derive_from_their_union(name: str) -> None:
  """The TS types are `(typeof X)[number]`: the tuple and its Literal are one spelling."""
  alias = {
    "CARD_ISSUERS": shared_types.CardIssuer,
    "SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS": shared_types.SupplierInvoiceReverseChargeKind,
    "COMPANY_MIGRATION_RESET_COUNT_KEYS": shared_types.CompanyMigrationResetCountKey,
    "CURRENCIES": shared_types.Currency,
    "INVOICE_QR_MODES": shared_types.InvoiceQrMode,
    "TRANSACTION_METHODS": shared_types.TransactionMethod,
  }[name]
  assert getattr(shared_types, name) == get_args(alias.__value__)


def test_foreign_currencies_are_every_currency_but_sek() -> None:
  assert shared_types.FOREIGN_CURRENCIES == tuple(c for c in shared_types.CURRENCIES if c != "SEK")


def test_every_skatteverket_ts_type_is_exported(parity_fixture) -> None:
  expected = parity_fixture("platform/skatteverket_types_shapes.expected.json.gz").cases[0].result
  assert sorted(name for name in expected if not hasattr(skatteverket_types, name)) == []


def test_skatteverket_type_shapes_match_the_ts(parity_fixture) -> None:
  expected = parity_fixture("platform/skatteverket_types_shapes.expected.json.gz").cases[0].result
  wrong = {
    name: (_shape(getattr(skatteverket_types, name), skatteverket_types), want)
    for name, want in expected.items()
    if _shape(getattr(skatteverket_types, name), skatteverket_types) != want
  }
  assert wrong == {}


def test_skatteverket_inline_object_types() -> None:
  """The TS's inline object types (SkattekontoLedgerTwin.combined_with's element, SkattekontoBatchResult.summary),
  which the compiler fixture only sees as `object`/`array`."""
  combined = skatteverket_types.SkattekontoLedgerTwinCombinedWith
  assert _shape(combined, skatteverket_types)["props"] == {
    "id": {"optional": False, "kinds": ["string"], "literals": [], "nullable": False},
    "transaktionsdatum": {"optional": False, "kinds": ["string"], "literals": [], "nullable": False},
    "transaktionstext": {"optional": False, "kinds": ["string"], "literals": [], "nullable": False},
    "belopp_skatteverket": {"optional": False, "kinds": ["number"], "literals": [], "nullable": False},
  }
  twin_hints = typing.get_type_hints(skatteverket_types.SkattekontoLedgerTwin)
  assert twin_hints["combined_with"] == list[combined]
  summary = skatteverket_types.SkattekontoBatchResultSummary
  assert typing.get_type_hints(skatteverket_types.SkattekontoBatchResult)["summary"] is summary
  assert typing.get_type_hints(summary) == {"total": int, "succeeded": int, "failed": int}


def test_skatteverket_money_is_decimal() -> None:
  """belopp_* are Numeric(14, 2) columns: Decimal, never float."""
  stored = typing.get_type_hints(skatteverket_types.StoredSkattekontoTransaction)
  assert stored["belopp_skatteverket"] is Decimal
  assert stored["belopp_kronofogden"] == Decimal | None
