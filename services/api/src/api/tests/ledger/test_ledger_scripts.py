"""ledger.script.01: scripts/generate-bas-account-numbers.ts and scripts/generate-taxonomy-registry.ts as
`api.cli ledger` commands. Accounted had no tests of its own for either script; its `--check` guards were the
contract, so these pin the output against Accounted's (docs/port/tools/parity/record_ledger_scripts.py and
record_ledger.py) and exercise the guards and the generator's failure modes."""

import gzip
import json
import re
from pathlib import Path

import openpyxl
import pytest
from api.cli.ledger import app, bas_account_numbers, taxonomy_registry
from api.cli.ledger.taxonomy_registry import TaxonomyError, parse_comp_base, parse_element_list, parse_tuple_model
from api.tests.parity.conftest import load_parity
from typer.testing import CliRunner

PARITY = Path(__file__).resolve().parents[1] / "parity" / "ledger"
ACCOUNTED_GENERATOR = '"generator": "scripts/generate-taxonomy-registry.ts"'
FORTKNOX_GENERATOR = f'"generator": "{taxonomy_registry.GENERATOR}"'

runner = CliRunner()


@pytest.fixture(scope="module")
def registry_json() -> str:
  return taxonomy_registry.build_registry()


# ── generate-taxonomy-registry ────────────────────────────────────────────────


def test_registry_matches_accounted_byte_for_byte(registry_json: str) -> None:
  accounted = gzip.decompress((PARITY / "taxonomy_registry_k2_ab.expected.json.gz").read_bytes()).decode("utf-8")
  assert registry_json.count(FORTKNOX_GENERATOR) == 1
  assert registry_json.replace(FORTKNOX_GENERATOR, ACCOUNTED_GENERATOR) == accounted


def test_registry_shape(registry_json: str) -> None:
  registry = json.loads(registry_json)
  meta = registry["_meta"]
  assert (meta["taxonomy"], meta["version"], meta["revision"]) == ("k2-ab", "2024-09-12", "2025-03-12")
  assert meta["conceptCount"] == len(registry["concepts"]) == 1078
  assert meta["tupleCount"] == len(registry["tuples"]) == 21
  assert list(registry["concepts"]) == sorted(registry["concepts"])
  # Fastställelseintyg concepts come from the comp-base XSD, tuple members missing from the element list from the
  # tuple model.
  sections = {s for c in registry["concepts"].values() for s in c["sections"]}
  assert {"faststallelseintyg", "tuple-model", "noter", "undertecknande"} <= sections
  assert all(c["ns"] == "se-bol-base" for c in registry["concepts"].values() if c["sections"] == ["faststallelseintyg"])


def test_registry_check_and_write(tmp_path: Path, registry_json: str) -> None:
  out = tmp_path / "generated" / "k2-ab-2024-09-12.json"
  stale = runner.invoke(app, ["generate-taxonomy-registry", "--check", "--out", str(out)])
  assert stale.exit_code == 1
  assert "Taxonomy registry is stale" in stale.output

  written = runner.invoke(app, ["generate-taxonomy-registry", "--out", str(out)])
  assert written.exit_code == 0, written.output
  assert "(1078 concepts, 21 tuples)" in written.output
  assert out.read_text(encoding="utf-8") == registry_json

  current = runner.invoke(app, ["generate-taxonomy-registry", "--check", "--out", str(out)])
  assert current.exit_code == 0
  assert "Taxonomy registry is up to date." in current.output

  out.write_text(registry_json.replace('"abstract": true', '"abstract": false', 1), encoding="utf-8")
  assert runner.invoke(app, ["generate-taxonomy-registry", "--check", "--out", str(out)]).exit_code == 1


_HEADER = ["Elementnamn", "Tillhör", "Standardrubrik", "Abstrakt", "Datatyp", "Saldo", "Periodtyp", "Typ"]


def _element_list(path: Path, sheets: dict[str, list[list[object]]]) -> Path:
  wb = openpyxl.Workbook()
  wb.remove(wb.active)  # type: ignore[arg-type]
  for title, rows in sheets.items():
    ws = wb.create_sheet(title)
    for row in rows:
      ws.append(row)
  wb.save(path)
  return path


def test_element_list_reads_cells_as_sheetjs_does(tmp_path: Path) -> None:
  path = _element_list(
    tmp_path / "list.xlsx",
    {
      "Noter": [
        _HEADER,
        ["  Foo  ", "se-gen-base", None, True, "xbrli:monetaryItemType", "debit", "instant", "item"],
        [],
        ["Bar", "se-gen-base", "Bar label", "false", None, "neither", "sometimes", "tuple"],
        [None, "se-gen-base", "skipped: no name"],
      ],
      "Balansräkning": [_HEADER, ["Foo", "se-gen-base", "other label", "true", "xbrli:monetaryItemType", "debit", "instant", "item"]],
    },
  )
  concepts = parse_element_list(path)
  assert concepts == {
    "Foo": {
      "ns": "se-gen-base",
      "label": "Foo",
      "abstract": True,
      "dataType": "xbrli:monetaryItemType",
      "balance": "debit",
      "periodType": "instant",
      "kind": "item",
      "sections": ["noter", "balansrakning"],
    },
    "Bar": {
      "ns": "se-gen-base",
      "label": "Bar label",
      "abstract": False,
      "dataType": None,
      "balance": None,
      "periodType": None,
      "kind": "tuple",
      "sections": ["noter"],
    },
  }


@pytest.mark.parametrize(
  ("sheets", "message"),
  [
    ({"Okänd flik": [_HEADER]}, 'Unknown sheet "Okänd flik" in element list: add it to SHEET_SECTIONS'),
    ({"Noter": [_HEADER[:-1]]}, 'Column "Typ" missing on sheet "Noter"'),
    ({"Noter": [_HEADER, ["Foo", None]]}, 'Row 1 on "Noter": missing Tillhör for Foo'),
    (
      {
        "Noter": [_HEADER, ["Foo", "se-gen-base", None, None, None, "debit"]],
        "Balansräkning": [_HEADER, ["Foo", "se-gen-base", None, None, None, None]],
      },
      'Concept Foo: "balance" differs between sheets (debit vs null)',
    ),
  ],
)
def test_element_list_rejects_a_spec_that_disagrees(tmp_path: Path, sheets: dict[str, list[list[object]]], message: str) -> None:
  path = _element_list(tmp_path / "list.xlsx", sheets)
  with pytest.raises(TaxonomyError, match=re.escape(message)):
    parse_element_list(path)


def test_tuple_model_adds_ab_tuples_and_missing_members(tmp_path: Path) -> None:
  header = ["Tillhör", "Elementnamn", "Typ", "AB"] + [None] * 8 + ["Obligatoriskt"]
  path = _element_list(
    tmp_path / "tuples.xlsx",
    {
      "Innehållsmodell": [
        ["super-header", None, None, None] + [None] * 8 + ["Obligatoriskt värde i Tuple"],
        [],  # blankrows: false drops it, so the labels are still rows[1]
        header,
        [None, "AbTuple", "xbrli:tuple", "JA"],
        ["se-gen-base", "Known", "xbrli:item"] + [None] * 9 + ["JA"],
        [None, "NewMember", "xbrli:item"],
        [None, "OtherTuple", "xbrli:tuple", "NEJ"],
        [None, "NotInAb", "xbrli:item"] + [None] * 9 + ["JA"],
      ]
    },
  )
  concepts: dict = {"Known": {"ns": "se-gen-base", "label": "Known", "kind": "item"}}
  tuples = parse_tuple_model(concepts, path)
  assert tuples == {
    "AbTuple": {
      "ns": "se-gaap-ext",
      "members": [{"name": "Known", "ns": "se-gen-base", "required": True}, {"name": "NewMember", "ns": "se-gaap-ext", "required": False}],
    }
  }
  assert concepts["AbTuple"]["kind"] == "tuple" and concepts["AbTuple"]["sections"] == ["tuple-model"]
  assert concepts["NewMember"] == {
    "ns": "se-gaap-ext",
    "label": "NewMember",
    "abstract": False,
    "dataType": "xbrli:stringItemType",
    "balance": None,
    "periodType": "duration",
    "kind": "item",
    "sections": ["tuple-model"],
  }
  assert concepts["Known"] == {"ns": "se-gen-base", "label": "Known", "kind": "item"}
  assert "NotInAb" not in concepts and "OtherTuple" not in concepts


def test_tuple_model_requires_its_columns(tmp_path: Path) -> None:
  path = _element_list(tmp_path / "tuples.xlsx", {"x": [["super"], ["Tillhör", "Elementnamn", "Typ"]]})
  with pytest.raises(TaxonomyError, match="Tuple model columns moved"):
    parse_tuple_model({}, path)


def test_comp_base_requires_the_schema_in_the_package(tmp_path: Path) -> None:
  import zipfile

  empty = tmp_path / "package.zip"
  with zipfile.ZipFile(empty, "w") as zf:
    zf.writestr("other.xsd", "")
  with pytest.raises(TaxonomyError, match="missing from taxonomy package"):
    parse_comp_base({}, empty)


# ── generate-bas-account-numbers ──────────────────────────────────────────────


def test_committed_bas_account_numbers_is_current() -> None:
  """The --check guard: the web module is what the catalogue renders to."""
  assert bas_account_numbers.OUT.read_text(encoding="utf-8") == bas_account_numbers.render_current()


def test_rendered_numbers_match_accounted() -> None:
  rendered = re.findall(r'^  "(\d+)",$', bas_account_numbers.render_current(), flags=re.MULTILINE)
  (case,) = load_parity("ledger/bas_account_numbers.expected.json.gz").cases
  assert rendered == case.result


def test_render_dedupes_and_sorts_as_js() -> None:
  text = bas_account_numbers.render_bas_account_numbers(["2010", "1010", "2010", "10100", "1011"])
  assert re.findall(r'^  "(\d+)",$', text, flags=re.MULTILINE) == ["1010", "10100", "1011", "2010"]
  assert "export function isStandardBASAccountNumber(accountNumber: string): boolean {" in text


def test_bas_account_numbers_check_and_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
  out = tmp_path / "bas-account-numbers.ts"
  monkeypatch.setattr(bas_account_numbers, "OUT", out)

  stale = runner.invoke(app, ["generate-bas-account-numbers", "--check"])
  assert stale.exit_code == 1
  assert "apps/web/src/lib/bookkeeping/bas-account-numbers.ts is stale" in stale.output

  assert runner.invoke(app, ["generate-bas-account-numbers"]).exit_code == 0
  assert out.read_text(encoding="utf-8") == bas_account_numbers.render_current()

  current = runner.invoke(app, ["generate-bas-account-numbers", "--check"])
  assert current.exit_code == 0
  assert "bas-account-numbers.ts is up to date" in current.output
