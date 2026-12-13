"""scripts/generate-taxonomy-registry.ts: the iXBRL taxonomy concept registries, generated from the official taxonomy
material committed in docs/reference/bokslut/taxonomi/.

Why generated (not hand-authored):
  - Which concepts a report may use, their namespace, balance (debit/credit), period type and datatype are fixed by
    the taxonomy. Hand-copying thousands of rows guarantees drift; a registry must be reproducible from the committed
    source.
  - Taxonomy versions are data, not code: each version is its own generated JSON file plus an entry point, leaving
    emitters for older versions untouched.

Two registries, two kinds of source:

  k2-ab-2024-09-12 (rev 2025-03-12), from the official element lists:
    - k2-ab-arsredovisning-elementlista-2024-09-12_rev20250312_sv.xlsx
      -> one sheet per delrapport (allmän info, FB, RR, BR, noter, ...)
    - tuple-innehallsmodell-arsredovisning-k2-2024-09-12.xlsx
      -> tuple -> ordered member model with per-member "obligatorisk" flag
    - taxonomi-paket-2024-09-12_rev20250312.zip
      -> se-comp-base-2020-12-01.xsd for the fastställelseintyg concepts

  k3-ab-2021-10-31 (rev 2026-08-31), from the taxonomy package itself:
    - taxonomi-paket-2026-08-31.zip, the package Bolagsverket and taxonomier.se publish (K3 2021-10-31 revised
      2026-08-31). Membership is the union of the presentation linkbases of the forms the K3 AB risbs entry point
      imports (fcd, fdr, fscie, fisbn, fbs, fcf, fdisc, fsign): the K3 forms have no calculation linkbases, so this
      registry is the only thing that keeps a concept outside the forms out of a generated document. Datatype,
      balance, period type and abstract come from the concept schemas' element declarations, labels from their
      standard Swedish label linkbases, tuple member order from the tuples' content model.
    - the same package's se-comp-base-2020-12-01.xsd for the fastställelseintyg (COA) concepts.

Output: the closing module's ixbrl/taxonomy/generated/<id>.json (OUT_DIR; --out-dir overrides it).
Deterministic: concepts sorted by name, no timestamps; --check regenerates every registry in memory and fails (exit 1)
when a committed file is stale.

  uv run python -m api.cli ledger generate-taxonomy-registry          # write registries
  uv run python -m api.cli ledger generate-taxonomy-registry --check  # CI guard

SheetJS -> openpyxl: sheet_to_json(header: 1, blankrows: false) is reproduced by `_sheet_rows` (cached values, rows
with no value dropped, cells read from column A as every sheet's range starts there) and `_cell_str` stringifies as
JS String() does before trimming. JSZip -> zipfile: `_zip_text` reads an entry as UTF-8.
"""

import hashlib
import io
import json
import posixpath
import re
import warnings
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

import openpyxl
from openpyxl.worksheet.worksheet import Worksheet

ROOT = Path(__file__).resolve().parents[6]
TAXONOMI_DIR = ROOT / "docs" / "reference" / "bokslut" / "taxonomi"
DOC_DIR = TAXONOMI_DIR / "dokumentation"

# Accounted: src/lib/bokslut/ixbrl/taxonomy/generated/. The closing module ports the registry reader
# (closing.api.06-.08) and may move this path when it lands.
OUT_DIR = ROOT / "services" / "api" / "src" / "api" / "closing" / "ixbrl" / "taxonomy" / "generated"

GENERATOR = "api.cli ledger generate-taxonomy-registry"

# ---------------------------------------------------------------------------
# K2 AB 2024-09-12: element lists (unchanged since the registry first shipped)
# ---------------------------------------------------------------------------

K2_PACKAGE_ZIP = TAXONOMI_DIR / "taxonomi-paket-2024-09-12_rev20250312.zip"
K2_ELEMENT_LIST = DOC_DIR / "k2-ab-arsredovisning-elementlista-2024-09-12_rev20250312_sv.xlsx"
K2_TUPLE_MODEL = DOC_DIR / "tuple-innehallsmodell-arsredovisning-k2-2024-09-12.xlsx"
K2_COMP_BASE_XSD_ENTRY = "taxonomi-paket-2024-09-12_rev20250312/xbrl.taxonomier.se/se/common/base/se-comp-base/2020-12-01/se-comp-base-2020-12-01.xsd"

# Sheet name (as it appears in the workbook) -> registry section key.
K2_SHEET_SECTIONS: dict[str, str] = {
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
  """Which delrapporter (element-list sheets, or K3 forms) list the concept."""
  enumeration: NotRequired[list[str]]
  """The only values the schema accepts, when the datatype restricts the string to an enumeration (the
  fastställelseintyg sentences and the företrädarroll). Absent for free values."""


class TupleMemberOut(TypedDict):
  name: str
  ns: str
  required: bool


class TupleOut(TypedDict):
  ns: str
  members: list[TupleMemberOut]


Tuples = dict[str, TupleOut]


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


def parse_element_list(path: Path = K2_ELEMENT_LIST) -> dict[str, ConceptOut]:
  wb = _load(path)
  concepts: dict[str, ConceptOut] = {}

  for ws in wb.worksheets:
    sheet_name = ws.title
    section = K2_SHEET_SECTIONS.get(sheet_name)
    if not section:
      raise TaxonomyError(f'Unknown sheet "{sheet_name}" in element list: add it to K2_SHEET_SECTIONS')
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


def parse_tuple_model(concepts: dict[str, ConceptOut], path: Path = K2_TUPLE_MODEL) -> Tuples:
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

  tuples: Tuples = {}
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


def _js_key(key: str) -> bytes:
  # Object.keys(...).sort(): UTF-16 code unit order.
  return key.encode("utf-16-be")


def _sorted_record[T](rec: dict[str, T]) -> dict[str, T]:
  return {key: rec[key] for key in sorted(rec, key=_js_key)}


def _decode_xml(text: str) -> str:
  """The five XML entities and numeric character references."""
  text = re.sub(r"&#x([0-9a-f]+);", lambda m: chr(int(m.group(1), 16)), text, flags=re.IGNORECASE)
  text = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), text)
  return text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&apos;", "'").replace("&amp;", "&")


def _attr_of(attr_text: str, name: str) -> str | None:
  m = re.search(f'(?:^|\\s){re.escape(name)}="([^"]*)"', attr_text)
  return m.group(1) if m else None


def _registry_json(registry: dict[str, Any]) -> str:
  """JSON.stringify(registry, null, 2) + newline."""
  return json.dumps(registry, indent=2, ensure_ascii=False) + "\n"


_COMPLEX_TYPE = re.compile(r'<xsd:complexType name="([^"]+)">([\s\S]*?)</xsd:complexType>')
_ENUMERATION = re.compile(r'<xsd:enumeration value="([^"]*)"\s*/>')
_ELEMENT_DECL = re.compile(r"<xsd:element ([^>]*)/>")


def parse_comp_base(xsd: str, concepts: dict[str, ConceptOut]) -> None:
  """The fastställelseintyg concepts (se-bol-base) come from Bolagsverket's comp-base schema inside a taxonomy package:
  they are not in any element list or K3 form. Parse the XSD element declarations directly, plus the enumerated string
  types several of them use: a value outside such a list is a schema error at Bolagsverket, so the allowed values
  travel with the concept and the fact writer refuses anything else at generation time."""
  enumerations: dict[str, list[str]] = {}
  for type_match in _COMPLEX_TYPE.finditer(xsd):
    values = [m.group(1) for m in _ENUMERATION.finditer(type_match.group(2))]
    if values:
      enumerations[f"se-comp-base:{type_match.group(1)}"] = values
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
    data_type = attr("type")
    enumeration = enumerations.get(data_type) if data_type else None
    concept: ConceptOut = {
      "ns": "se-bol-base",
      "label": name,
      "abstract": attr("abstract") == "true",
      "dataType": data_type,
      "balance": None,
      "periodType": "duration" if period_type == "duration" else "instant" if period_type == "instant" else None,
      "kind": "tuple" if subst == "xbrli:tuple" else "item",
      "sections": ["faststallelseintyg"],
    }
    if enumeration:
      concept["enumeration"] = enumeration
    concepts[name] = concept


def _zip_text(zf: zipfile.ZipFile, path: str) -> str:
  try:
    return zf.read(path).decode("utf-8")
  except KeyError as exc:
    raise TaxonomyError(f"{path} missing from taxonomy package") from exc


def build_k2_registry(element_list: Path = K2_ELEMENT_LIST, tuple_model: Path = K2_TUPLE_MODEL, package_zip: Path = K2_PACKAGE_ZIP) -> str:
  """The K2 registry JSON exactly as JSON.stringify(registry, null, 2) + newline wrote it."""
  concepts = parse_element_list(element_list)
  tuples = parse_tuple_model(concepts, tuple_model)
  with zipfile.ZipFile(package_zip) as zf:
    parse_comp_base(_zip_text(zf, K2_COMP_BASE_XSD_ENTRY), concepts)

  registry: dict[str, Any] = {
    "_meta": {
      "taxonomy": "k2-ab",
      "version": "2024-09-12",
      "revision": "2025-03-12",
      "generator": GENERATOR,
      "sources": {
        "k2-ab-arsredovisning-elementlista-2024-09-12_rev20250312_sv.xlsx": _sha256(element_list.read_bytes()),
        "tuple-innehallsmodell-arsredovisning-k2-2024-09-12.xlsx": _sha256(tuple_model.read_bytes()),
        "se-comp-base-2020-12-01.xsd": K2_COMP_BASE_XSD_ENTRY,
      },
      "conceptCount": len(concepts),
      "tupleCount": len(tuples),
    },
    "concepts": _sorted_record(concepts),
    "tuples": _sorted_record(tuples),
  }
  return _registry_json(registry)


# ---------------------------------------------------------------------------
# Package registries (K3): forms' presentation linkbases + concept schemas
# ---------------------------------------------------------------------------


class SchemaSpec(TypedDict):
  xsd: str
  labels: str


@dataclass(frozen=True)
class PackageRegistrySpec:
  taxonomy: str
  version: str
  revision: str
  package_file: str
  """File name inside docs/reference/bokslut/taxonomi/."""
  package_root: str
  """Directory inside the zip that maps to http://xbrl.taxonomier.se/."""
  forms: dict[str, str]
  """Form key -> presentation linkbase (path under package_root)."""
  schemas: dict[str, SchemaSpec]
  """Concept schemas the forms point into: prefix -> schema and its standard Swedish label linkbase (paths under
  package_root)."""
  comp_base_xsd: str
  """se-comp-base schema for the fastställelseintyg (path under package_root)."""


def _k3_form(form: str) -> str:
  return f"se/fr/gaap/k3/form/se-k3-{form}/2021-10-31/se-k3-{form}-2021-10-31-presentation.xml"


# The forms se-k3-risbs-2021-10-31.xsd imports, in its order.
K3_AB_2021_10_31 = PackageRegistrySpec(
  taxonomy="k3-ab",
  version="2021-10-31",
  revision="2026-08-31",
  package_file="taxonomi-paket-2026-08-31.zip",
  package_root="taxonomi-paket-2026-08-31/xbrl.taxonomier.se/",
  forms={form: _k3_form(form) for form in ["fcd", "fdr", "fscie", "fisbn", "fbs", "fcf", "fdisc", "fsign"]},
  schemas={
    "se-gen-base": {
      "xsd": "se/common/base/se-gen-base/2021-10-31/se-gen-base-2021-10-31.xsd",
      "labels": "se/common/base/se-gen-base/2021-10-31/se-gen-base-2021-10-31-label-std-sv.xml",
    },
    "se-cd-base": {
      "xsd": "se/common/base/se-cd-base/2021-10-31/se-cd-base-2021-10-31.xsd",
      "labels": "se/common/base/se-cd-base/2021-10-31/se-cd-base-2021-10-31-label-std-sv.xml",
    },
    "se-mem-base": {
      "xsd": "se/common/base/se-mem-base/2021-10-31/se-mem-base-2021-10-31.xsd",
      "labels": "se/common/base/se-mem-base/2021-10-31/se-mem-base-2021-10-31-label-std-sv.xml",
    },
    "se-gaap-ext": {
      "xsd": "se/common/domain/gaap/shared/concept/se-gaap-ext/2021-10-31/se-gaap-ext-2021-10-31.xsd",
      "labels": "se/common/domain/gaap/shared/concept/se-gaap-ext/2021-10-31/se-gaap-ext-2021-10-31-label-std-sv.xml",
    },
  },
  comp_base_xsd="se/common/base/se-comp-base/2020-12-01/se-comp-base-2020-12-01.xsd",
)


@dataclass
class TupleMemberRef:
  ref: str
  min_occurs: float


@dataclass
class ElementDecl:
  name: str
  type: str | None
  substitution_group: str | None
  period_type: str | None
  balance: str | None
  abstract: bool
  members: list[TupleMemberRef]
  """Tuples: the content model's element refs, in order, with minOccurs."""


# Self-closing declarations (items) and declarations with a body (tuples).
_DECL = re.compile(r'<xsd:element ((?:(?!/>)[^>])*name="[^"]+"[^>]*?)(/>|>([\s\S]*?)</xsd:element>)')
_MEMBER = re.compile(r"<xsd:element ([^>]*?)/>")


def _js_number(text: str) -> float:
  """Number(text) for a minOccurs attribute (NaN when it is not numeric)."""
  try:
    return float(text.strip(_JS_WHITESPACE) or "0")
  except ValueError:
    return float("nan")


def parse_element_decls(xsd: str) -> dict[str, ElementDecl]:
  """Every top-level element declaration of a concept schema."""
  decls: dict[str, ElementDecl] = {}
  for match in _DECL.finditer(xsd):
    attr_text = match.group(1)
    body = match.group(3) or ""
    name = _attr_of(attr_text, "name")
    if not name:
      continue
    members = [
      TupleMemberRef(ref=_attr_of(member.group(1), "ref") or "", min_occurs=_js_number(_attr_of(member.group(1), "minOccurs") or "1"))
      for member in _MEMBER.finditer(body)
    ]
    decls[name] = ElementDecl(
      name=name,
      type=_attr_of(attr_text, "type"),
      substitution_group=_attr_of(attr_text, "substitutionGroup"),
      period_type=_attr_of(attr_text, "xbrli:periodType"),
      balance=_attr_of(attr_text, "xbrli:balance"),
      abstract=_attr_of(attr_text, "abstract") == "true",
      members=[member for member in members if len(member.ref) > 0],
    )
  return decls


_LOC = re.compile(r"<link:loc ([^>]*?)/?>")
_LABEL = re.compile(r"<link:label ([^>]*?)>([\s\S]*?)</link:label>")
_LABEL_ARC = re.compile(r"<link:labelArc ([^>]*?)/?>")
_STANDARD_LABEL_ROLE = "http://www.xbrl.org/2003/role/label"


def parse_standard_labels(linkbase: str) -> dict[str, str]:
  """Standard labels (role http://www.xbrl.org/2003/role/label) by concept id."""
  locs: dict[str, str] = {}  # loc label -> concept id
  for m in _LOC.finditer(linkbase):
    href = _attr_of(m.group(1), "xlink:href")
    label = _attr_of(m.group(1), "xlink:label")
    if href and label:
      locs[label] = href[href.find("#") + 1 :]
  resources: dict[str, str] = {}  # resource label -> text
  for m in _LABEL.finditer(linkbase):
    if _attr_of(m.group(1), "xlink:role") != _STANDARD_LABEL_ROLE:
      continue
    label = _attr_of(m.group(1), "xlink:label")
    if label:
      resources[label] = _decode_xml(m.group(2).strip(_JS_WHITESPACE))
  labels: dict[str, str] = {}
  for m in _LABEL_ARC.finditer(linkbase):
    source = _attr_of(m.group(1), "xlink:from")
    to = _attr_of(m.group(1), "xlink:to")
    concept_id = locs.get(source) if source else None
    text = resources.get(to) if to else None
    if concept_id and text is not None and concept_id not in labels:
      labels[concept_id] = text
  return labels


def presentation_concepts(linkbase: str, linkbase_path: str, spec: PackageRegistrySpec) -> list[str]:
  """Concept ids ("se-gen-base_Nettoomsattning") a presentation linkbase points at."""
  ids: dict[str, None] = {}
  for m in _LOC.finditer(linkbase):
    href = _attr_of(m.group(1), "xlink:href")
    if not href:
      continue
    file, _, concept_id = href.partition("#")
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(linkbase_path), file))
    # Role schemas name the form's extended link role, never a concept.
    if "/role/" in resolved:
      continue
    prefix = next((p for p, schema in spec.schemas.items() if schema["xsd"] == resolved), None)
    if not prefix:
      raise TaxonomyError(f"{linkbase_path} points into {resolved}, which is not a known concept schema: add it to the spec")
    if not concept_id.startswith(f"{prefix}_"):
      raise TaxonomyError(f"{linkbase_path}: id {concept_id} does not belong to {prefix}")
    ids[concept_id] = None
  return list(ids)


def _concept_from_decl(prefix: str, decl: ElementDecl, label: str | None, sections: list[str]) -> ConceptOut:
  is_tuple = decl.substitution_group == "xbrli:tuple"
  return {
    "ns": prefix,
    "label": label if label is not None else decl.name,
    "abstract": decl.abstract,
    "dataType": None if is_tuple else decl.type,
    "balance": "debit" if decl.balance == "debit" else "credit" if decl.balance == "credit" else None,
    "periodType": "duration" if decl.period_type == "duration" else "instant" if decl.period_type == "instant" else None,
    "kind": "tuple" if is_tuple else "item",
    "sections": sections,
  }


def build_package_registry(spec: PackageRegistrySpec, taxonomi_dir: Path = TAXONOMI_DIR) -> str:
  """A package registry's JSON exactly as JSON.stringify(registry, null, 2) + newline wrote it."""
  package_bytes = (taxonomi_dir / spec.package_file).read_bytes()
  with zipfile.ZipFile(io.BytesIO(package_bytes)) as zf:

    def read(path: str) -> str:
      return _zip_text(zf, spec.package_root + path)

    decls_by_prefix: dict[str, dict[str, ElementDecl]] = {}
    labels_by_prefix: dict[str, dict[str, str]] = {}
    for prefix, schema in spec.schemas.items():
      decls_by_prefix[prefix] = parse_element_decls(read(schema["xsd"]))
      labels_by_prefix[prefix] = parse_standard_labels(read(schema["labels"]))

    concepts: dict[str, ConceptOut] = {}

    def add(prefix: str, name: str, section: str) -> ConceptOut:
      existing = concepts.get(name)
      if existing is not None:
        if existing["ns"] != prefix:
          raise TaxonomyError(f"Concept {name} is declared in both {existing['ns']} and {prefix}: the registry is keyed by local name")
        if section not in existing["sections"]:
          existing["sections"].append(section)
        return existing
      decl = decls_by_prefix.get(prefix, {}).get(name)
      if decl is None:
        schema = spec.schemas.get(prefix)
        raise TaxonomyError(f"Concept {prefix}:{name} has no declaration in {schema['xsd'] if schema else 'undefined'}")
      concept = _concept_from_decl(prefix, decl, labels_by_prefix.get(prefix, {}).get(f"{prefix}_{name}"), [section])
      concepts[name] = concept
      return concept

    for form, path in spec.forms.items():
      for concept_id in presentation_concepts(read(path), path, spec):
        separator = concept_id.find("_")
        add(concept_id[:separator], concept_id[separator + 1 :], form)

    # Tuples of the forms with their content model, in schema order. A member the presentation leaves out still has
    # to be emittable inside its tuple.
    tuples: Tuples = {}
    for name, concept in list(concepts.items()):
      if concept["kind"] != "tuple":
        continue
      decl = decls_by_prefix.get(concept["ns"], {}).get(name)
      members: list[TupleMemberOut] = []
      for member in decl.members if decl else []:
        member_prefix, _, member_name = member.ref.partition(":")
        add(member_prefix, member_name, "tuple-model")
        members.append({"name": member_name, "ns": member_prefix, "required": member.min_occurs > 0})
      tuples[name] = {"ns": concept["ns"], "members": members}

    parse_comp_base(read(spec.comp_base_xsd), concepts)

  registry: dict[str, Any] = {
    "_meta": {
      "taxonomy": spec.taxonomy,
      "version": spec.version,
      "revision": spec.revision,
      "generator": GENERATOR,
      "sources": {spec.package_file: _sha256(package_bytes)},
      "forms": list(spec.forms),
      "conceptCount": len(concepts),
      "tupleCount": len(tuples),
    },
    "concepts": _sorted_record(concepts),
    "tuples": _sorted_record(tuples),
  }
  return _registry_json(registry)


# ---------------------------------------------------------------------------

REGISTRIES: list[tuple[str, Callable[[], str]]] = [
  ("k2-ab-2024-09-12.json", build_k2_registry),
  ("k3-ab-2021-10-31.json", lambda: build_package_registry(K3_AB_2021_10_31)),
]


def stale_registries(out_dir: Path = OUT_DIR) -> list[Path]:
  """The registry files whose committed text differs from what their source generates (missing ones included)."""
  stale: list[Path] = []
  for file, build in REGISTRIES:
    out = out_dir / file
    committed = out.read_text(encoding="utf-8") if out.exists() else None
    if committed != build():
      stale.append(out)
  return stale


def write(out_dir: Path = OUT_DIR) -> list[tuple[Path, int, int]]:
  """Write every registry; returns (path, concept count, tuple count) per registry."""
  written: list[tuple[Path, int, int]] = []
  for file, build in REGISTRIES:
    out = out_dir / file
    text = build()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    meta = json.loads(text)["_meta"]
    written.append((out, meta["conceptCount"], meta["tupleCount"]))
  return written
