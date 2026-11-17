"""scripts/generate-taxonomy-registry.ts: the iXBRL taxonomy concept registry, generated from the official
Bolagsverket/taxonomier.se element lists in docs/reference/bokslut/taxonomi/dokumentation/.

Why generated (not hand-authored):
  - The element lists (xlsx) are the official mapping spec for which concepts exist per delrapport, their namespace,
    balance (debit/credit) and period type. Hand-copying ~1 300 rows guarantees drift; the registry must be
    reproducible from the committed spec files.
  - The September 2026 taxonomy generation replaces tuples with dimensions: taxonomy versions are data, not code. New
    versions become new generated JSON files + a new entry point, leaving emitters for older versions untouched.

Sources (committed in docs/reference/bokslut/):
  - k2-ab-arsredovisning-elementlista-2024-09-12_rev20250312_sv.xlsx
    -> one sheet per delrapport (allmän info, FB, RR, BR, noter, underskrifter…)
  - tuple-innehallsmodell-arsredovisning-k2-2024-09-12.xlsx
    -> tuple -> ordered member model with per-member "obligatorisk" flag
  - taxonomi-paket-2024-09-12_rev20250312.zip
    -> se-comp-base-2020-12-01.xsd parsed for the fastställelseintyg concepts (se-bol-base), which are not part of any
       element list

Output: the closing module's ixbrl/taxonomy/generated/k2-ab-2024-09-12.json (OUT_PATH; --out overrides it).
Deterministic: concepts sorted by name, no timestamps; --check regenerates in memory and fails (exit 1) when the
committed file is stale.

  uv run python -m api.cli ledger generate-taxonomy-registry          # write registry
  uv run python -m api.cli ledger generate-taxonomy-registry --check  # CI guard

SheetJS -> openpyxl: sheet_to_json(header: 1, blankrows: false) is reproduced by `_sheet_rows` (cached values, rows
with no value dropped, cells read from column A as every sheet's range starts there) and `_cell_str` stringifies as
JS String() does before trimming.
"""

import hashlib
import json
import re
import warnings
import zipfile
from pathlib import Path
from typing import Any, Literal, TypedDict

import openpyxl
from openpyxl.worksheet.worksheet import Worksheet

ROOT = Path(__file__).resolve().parents[6]
DOC_DIR = ROOT / "docs" / "reference" / "bokslut" / "taxonomi" / "dokumentation"
PACKAGE_ZIP = ROOT / "docs" / "reference" / "bokslut" / "taxonomi" / "taxonomi-paket-2024-09-12_rev20250312.zip"
ELEMENT_LIST = DOC_DIR / "k2-ab-arsredovisning-elementlista-2024-09-12_rev20250312_sv.xlsx"
TUPLE_MODEL = DOC_DIR / "tuple-innehallsmodell-arsredovisning-k2-2024-09-12.xlsx"
COMP_BASE_XSD_ENTRY = "taxonomi-paket-2024-09-12_rev20250312/xbrl.taxonomier.se/se/common/base/se-comp-base/2020-12-01/se-comp-base-2020-12-01.xsd"

# Accounted: src/lib/bokslut/ixbrl/taxonomy/generated/. The closing module ports the registry reader
# (closing.api.06-.08) and may move this path when it lands.
OUT_PATH = ROOT / "services" / "api" / "src" / "api" / "closing" / "ixbrl" / "taxonomy" / "generated" / "k2-ab-2024-09-12.json"

GENERATOR = "api.cli ledger generate-taxonomy-registry"

# Sheet name (as it appears in the workbook) -> registry section key.
SHEET_SECTIONS: dict[str, str] = {
  "Allmän information": "allman-information",
  "Förvaltningsberättelse": "forvaltningsberattelse",
  "Kostnadsslagsindelad resultatr": "rr-kostnadsslagsindelad",
  "Förkortad kostnadsslagsindelad": "rr-kostnadsslagsindelad-forkortad",
  "Balansräkning": "balansrakning",
  "Förkortad balansräkning": "balansrakning-forkortad",
  "Kassaflödesanalys indirekt met": "kassaflodesanalys",
  "Noter": "noter",
  # Trailing space is present in the workbook sheet name.
  "Undertecknande av företrädare ": "undertecknande",
}


class ConceptOut(TypedDict):
  ns: str
  """Namespace prefix, e.g. "se-gen-base". Resolved to a URI by the entry points."""
  label: str
  """Standardrubrik: the official presentation label."""
  abstract: bool
  dataType: str | None
  """XBRL datatype, e.g. "xbrli:monetaryItemType". None for tuples."""
  balance: Literal["debit", "credit"] | None
  periodType: Literal["duration", "instant"] | None
  kind: Literal["item", "tuple"]
  sections: list[str]
  """Which delrapporter (sheets) list the concept."""


class TupleMemberOut(TypedDict):
  name: str
  ns: str
  required: bool


class TupleOut(TypedDict):
  ns: str
  members: list[TupleMemberOut]


class TaxonomyError(Exception):
  """The spec files disagree with the generator (Accounted threw Error)."""


def _sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


# String.prototype.trim(): ECMAScript WhiteSpace and LineTerminator.
_JS_WHITESPACE = "\t\n\v\f\r                  　﻿"


def _js_string(v: object) -> str:
  """String(v) for the values a worksheet holds."""
  if isinstance(v, bool):
    return "true" if v else "false"
  if isinstance(v, float) and v.is_integer():
    return str(int(v))
  return str(v)


def _cell_str(v: object) -> str | None:
  if v is None:
    return None
  s = _js_string(v).strip(_JS_WHITESPACE)
  return s if len(s) > 0 else None


def _at(row: tuple[object, ...], i: int) -> object:
  """row[i] in JS: undefined (None) past the end or for a missing index."""
  return row[i] if 0 <= i < len(row) else None


def _sheet_rows(ws: Worksheet) -> list[tuple[object, ...]]:
  """XLSX.utils.sheet_to_json(ws, {header: 1, blankrows: false})."""
  if ws.min_column != 1:
    # SheetJS indexes from the range's first column; the hard-coded tuple-model index assumes column A.
    raise TaxonomyError(f'Sheet "{ws.title}" does not start at column A: update the generator')
  return [row for row in ws.iter_rows(values_only=True) if any(v is not None for v in row)]


def _index(header: tuple[object, ...], label: str) -> int:
  """header.indexOf(label): -1 when absent."""
  for i, v in enumerate(header):
    if v == label:
      return i
  return -1


def _load(path: Path) -> openpyxl.Workbook:
  with warnings.catch_warnings():
    # The Bolagsverket workbooks carry no default style; openpyxl warns and applies its own, which reads the same.
    warnings.filterwarnings("ignore", message="Workbook contains no default style", category=UserWarning)
    return openpyxl.load_workbook(path, data_only=True)


def parse_element_list(path: Path = ELEMENT_LIST) -> dict[str, ConceptOut]:
  wb = _load(path)
  concepts: dict[str, ConceptOut] = {}

  for ws in wb.worksheets:
    sheet_name = ws.title
    section = SHEET_SECTIONS.get(sheet_name)
    if not section:
      raise TaxonomyError(f'Unknown sheet "{sheet_name}" in element list: add it to SHEET_SECTIONS')
    rows = _sheet_rows(ws)
    header = rows[0]

    def col(label: str, header: tuple[object, ...] = header, sheet_name: str = sheet_name) -> int:
      i = _index(header, label)
      if i == -1:
        raise TaxonomyError(f'Column "{label}" missing on sheet "{sheet_name}"')
      return i

    i_el = col("Elementnamn")
    i_ns = col("Tillhör")
    i_label = col("Standardrubrik")
    i_abstract = col("Abstrakt")
    i_data_type = col("Datatyp")
    i_balance = col("Saldo")
    i_period_type = col("Periodtyp")
    i_kind = col("Typ")

    for r in range(1, len(rows)):
      row = rows[r]
      name = _cell_str(_at(row, i_el))
      if not name:
        continue
      ns = _cell_str(_at(row, i_ns))
      if not ns:
        raise TaxonomyError(f'Row {r} on "{sheet_name}": missing Tillhör for {name}')
      balance_raw = _cell_str(_at(row, i_balance))
      period_raw = _cell_str(_at(row, i_period_type))
      kind_raw = _cell_str(_at(row, i_kind))
      label = _cell_str(_at(row, i_label))
      parsed: ConceptOut = {
        "ns": ns,
        "label": label if label is not None else name,
        "abstract": _cell_str(_at(row, i_abstract)) == "true",
        "dataType": _cell_str(_at(row, i_data_type)),
        "balance": "debit" if balance_raw == "debit" else "credit" if balance_raw == "credit" else None,
        "periodType": "duration" if period_raw == "duration" else "instant" if period_raw == "instant" else None,
        "kind": "tuple" if kind_raw == "tuple" else "item",
        "sections": [section],
      }
      existing = concepts.get(name)
      if existing is not None:
        # Same element listed on several sheets (shared concepts). Attribute mismatches would mean the spec
        # disagrees with itself: fail loudly.
        for key in ("ns", "dataType", "balance", "periodType", "kind"):
          if existing[key] != parsed[key]:  # type: ignore[literal-required]
            raise TaxonomyError(
              f'Concept {name}: "{key}" differs between sheets ({_js_display(existing[key])} vs {_js_display(parsed[key])})'  # type: ignore[literal-required]
            )
        if section not in existing["sections"]:
          existing["sections"].append(section)
      else:
        concepts[name] = parsed
  return concepts


def _js_display(v: object) -> str:
  """String(v) in an error message (null prints as "null")."""
  return "null" if v is None else _js_string(v)


def parse_tuple_model(concepts: dict[str, ConceptOut], path: Path = TUPLE_MODEL) -> dict[str, TupleOut]:
  wb = _load(path)
  rows = _sheet_rows(wb.worksheets[0])
  # Row 0 is a super-header ("Obligatoriskt värde i Tuple" lives at index 12); row 1 holds the real column labels.
  header = rows[1]
  i_ns = _index(header, "Tillhör")
  i_el = _index(header, "Elementnamn")
  i_kind = _index(header, "Typ")
  i_ab = _index(header, "AB")
  i_required = 12
  if i_ns == -1 or i_el == -1 or i_kind == -1 or i_ab == -1:
    raise TaxonomyError("Tuple model columns moved: update parse_tuple_model")

  tuples: dict[str, TupleOut] = {}
  current: tuple[str, bool] | None = None
  for r in range(2, len(rows)):
    row = rows[r]
    name = _cell_str(_at(row, i_el))
    if not name:
      continue
    kind = _cell_str(_at(row, i_kind))
    ns = _cell_str(_at(row, i_ns)) or "se-gaap-ext"
    if kind == "xbrli:tuple":
      in_ab = _cell_str(_at(row, i_ab)) == "JA"
      current = (name, in_ab)
      if in_ab:
        tuples[name] = {"ns": ns, "members": []}
    elif kind == "xbrli:item" and current is not None and current[1]:
      tuples[current[0]]["members"].append({"name": name, "ns": ns, "required": _cell_str(_at(row, i_required)) == "JA"})

  # Tuples used by K2 AB must also exist as concepts (the element list carries the ones that appear in the K2 AB
  # report; the tuple model spans all company forms). Members referenced but missing from the element list are added
  # as items so the registry is self-contained.
  for name, t in tuples.items():
    if name not in concepts:
      concepts[name] = {
        "ns": t["ns"],
        "label": name,
        "abstract": False,
        "dataType": None,
        "balance": None,
        "periodType": None,
        "kind": "tuple",
        "sections": ["tuple-model"],
      }
    for m in t["members"]:
      if m["name"] not in concepts:
        concepts[m["name"]] = {
          "ns": m["ns"],
          "label": m["name"],
          "abstract": False,
          "dataType": "xbrli:stringItemType",
          "balance": None,
          "periodType": "duration",
          "kind": "item",
          "sections": ["tuple-model"],
        }
  return tuples


_ELEMENT_DECL = re.compile(r"<xsd:element ([^>]*)/>")


def parse_comp_base(concepts: dict[str, ConceptOut], package_zip: Path = PACKAGE_ZIP) -> None:
  """The fastställelseintyg concepts (se-bol-base) come from Bolagsverket's comp-base schema inside the taxonomy
  package: they are not in any element list. Parse the XSD element declarations directly."""
  with zipfile.ZipFile(package_zip) as zf:
    try:
      xsd = zf.read(COMP_BASE_XSD_ENTRY).decode("utf-8")
    except KeyError as exc:
      raise TaxonomyError(f"{COMP_BASE_XSD_ENTRY} missing from taxonomy package") from exc
  for decl in _ELEMENT_DECL.finditer(xsd):
    attr_text = decl.group(1)

    def attr(n: str, attr_text: str = attr_text) -> str | None:
      m = re.search(f'{n}="([^"]*)"', attr_text)
      return m.group(1) if m else None

    name = attr("name")
    if not name:
      continue
    subst = attr("substitutionGroup")
    period_type = attr("xbrli:periodType")
    concepts[name] = {
      "ns": "se-bol-base",
      "label": name,
      "abstract": attr("abstract") == "true",
      "dataType": attr("type"),
      "balance": None,
      "periodType": "duration" if period_type == "duration" else "instant" if period_type == "instant" else None,
      "kind": "tuple" if subst == "xbrli:tuple" else "item",
      "sections": ["faststallelseintyg"],
    }


def _js_key(key: str) -> bytes:
  # Object.keys(...).sort(): UTF-16 code unit order.
  return key.encode("utf-16-be")


def _sorted_record[T](rec: dict[str, T]) -> dict[str, T]:
  return {key: rec[key] for key in sorted(rec, key=_js_key)}


def build_registry(element_list: Path = ELEMENT_LIST, tuple_model: Path = TUPLE_MODEL, package_zip: Path = PACKAGE_ZIP) -> str:
  """The registry JSON exactly as JSON.stringify(registry, null, 2) + newline wrote it."""
  concepts = parse_element_list(element_list)
  tuples = parse_tuple_model(concepts, tuple_model)
  parse_comp_base(concepts, package_zip)

  registry: dict[str, Any] = {
    "_meta": {
      "taxonomy": "k2-ab",
      "version": "2024-09-12",
      "revision": "2025-03-12",
      "generator": GENERATOR,
      "sources": {
        "k2-ab-arsredovisning-elementlista-2024-09-12_rev20250312_sv.xlsx": _sha256(element_list.read_bytes()),
        "tuple-innehallsmodell-arsredovisning-k2-2024-09-12.xlsx": _sha256(tuple_model.read_bytes()),
        "se-comp-base-2020-12-01.xsd": COMP_BASE_XSD_ENTRY,
      },
      "conceptCount": len(concepts),
      "tupleCount": len(tuples),
    },
    "concepts": _sorted_record(concepts),
    "tuples": _sorted_record(tuples),
  }
  return json.dumps(registry, indent=2, ensure_ascii=False) + "\n"


def is_current(out: Path = OUT_PATH) -> bool:
  committed = out.read_text(encoding="utf-8") if out.exists() else None
  return committed == build_registry()


def write(out: Path = OUT_PATH) -> tuple[int, int]:
  """Write the registry; returns (concept count, tuple count)."""
  text = build_registry()
  out.parent.mkdir(parents=True, exist_ok=True)
  out.write_text(text, encoding="utf-8")
  meta = json.loads(text)["_meta"]
  return meta["conceptCount"], meta["tupleCount"]
