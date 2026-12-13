"""ledger.script.01: scripts/generate-bas-account-numbers.ts and scripts/generate-taxonomy-registry.ts as
`api.cli ledger` commands. Accounted had no tests of its own for either script; its `--check` guards were the
contract, so these pin the output against Accounted's (docs/port/tools/parity/record_ledger_scripts.py and
record_ledger.py) and exercise the guards and the generator's failure modes."""

import gzip
import json
import re
import zipfile
from pathlib import Path

import openpyxl
import pytest
from api.cli.ledger import app, bas_account_numbers, taxonomy_registry
from api.cli.ledger.taxonomy_registry import (
  TaxonomyError,
  _zip_text,
  parse_comp_base,
  parse_element_decls,
  parse_element_list,
  parse_standard_labels,
  parse_tuple_model,
  presentation_concepts,
)
from api.tests.parity.conftest import load_parity
from typer.testing import CliRunner

PARITY = Path(__file__).resolve().parents[1] / "parity" / "ledger"
ACCOUNTED_GENERATOR = '"generator": "scripts/generate-taxonomy-registry.ts"'
FORTKNOX_GENERATOR = f'"generator": "{taxonomy_registry.GENERATOR}"'

runner = CliRunner()


@pytest.fixture(scope="module")
def registry_json() -> str:
  return taxonomy_registry.build_k2_registry()


@pytest.fixture(scope="module")
def k3_registry_json() -> str:
  return taxonomy_registry.build_package_registry(taxonomy_registry.K3_AB_2021_10_31)


# ── generate-taxonomy-registry ────────────────────────────────────────────────


def _accounted(fixture: str) -> str:
  return gzip.decompress((PARITY / f"{fixture}.expected.json.gz").read_bytes()).decode("utf-8")


def test_registry_matches_accounted_byte_for_byte(registry_json: str) -> None:
  assert registry_json.count(FORTKNOX_GENERATOR) == 1
  assert registry_json.replace(FORTKNOX_GENERATOR, ACCOUNTED_GENERATOR) == _accounted("taxonomy_registry_k2_ab")


def test_k3_registry_matches_accounted_byte_for_byte(k3_registry_json: str) -> None:
  assert k3_registry_json.count(FORTKNOX_GENERATOR) == 1
  assert k3_registry_json.replace(FORTKNOX_GENERATOR, ACCOUNTED_GENERATOR) == _accounted("taxonomy_registry_k3_ab")


ENUMERATED = [
  "ArsstammaResultatDispositionGodkannaStyrelsensForslag",
  "ArsstammaResultatDispositionInteGodkannaStyrelsensForslag",
  "FaststallelseResultatBalansrakning",
  "FaststallelseResultatBalansrakningKoncern",
  "IntygandeOriginalInnehall",
  "UnderskriftFaststallelseintygElektroniskt",
  "UnderskriftFaststallelseintygForetradareForetradarroll",
]


def test_registry_shape(registry_json: str) -> None:
  registry = json.loads(registry_json)
  meta = registry["_meta"]
  assert (meta["taxonomy"], meta["version"], meta["revision"]) == ("k2-ab", "2024-09-12", "2025-03-12")
  assert "forms" not in meta
  assert meta["conceptCount"] == len(registry["concepts"]) == 1078
  assert meta["tupleCount"] == len(registry["tuples"]) == 21
  assert list(registry["concepts"]) == sorted(registry["concepts"])
  # Fastställelseintyg concepts come from the comp-base XSD, tuple members missing from the element list from the
  # tuple model.
  sections = {s for c in registry["concepts"].values() for s in c["sections"]}
  assert {"faststallelseintyg", "tuple-model", "noter", "undertecknande"} <= sections
  assert all(c["ns"] == "se-bol-base" for c in registry["concepts"].values() if c["sections"] == ["faststallelseintyg"])
  # The enumerated comp-base string types travel with their concepts.
  assert [name for name, c in registry["concepts"].items() if "enumeration" in c] == ENUMERATED


def test_k3_registry_shape(k3_registry_json: str) -> None:
  registry = json.loads(k3_registry_json)
  meta = registry["_meta"]
  assert (meta["taxonomy"], meta["version"], meta["revision"]) == ("k3-ab", "2021-10-31", "2026-08-31")
  assert meta["forms"] == ["fcd", "fdr", "fscie", "fisbn", "fbs", "fcf", "fdisc", "fsign"]
  assert list(meta["sources"]) == ["taxonomi-paket-2026-08-31.zip"]
  assert meta["conceptCount"] == len(registry["concepts"]) == 1989
  assert meta["tupleCount"] == len(registry["tuples"]) == 53
  # Labels from the standard Swedish label linkbase, attributes from the schema, sections from the forms.
  assert registry["concepts"]["Nettoomsattning"] == {
    "ns": "se-gen-base",
    "label": "Nettoomsättning",
    "abstract": False,
    "dataType": "xbrli:monetaryItemType",
    "balance": "credit",
    "periodType": "duration",
    "kind": "item",
    "sections": ["fdr", "fisbn", "fdisc"],
  }
  assert [name for name, c in registry["concepts"].items() if "enumeration" in c] == ENUMERATED


def test_registry_check_and_write(tmp_path: Path, registry_json: str, k3_registry_json: str) -> None:
  out_dir = tmp_path / "generated"
  stale = runner.invoke(app, ["generate-taxonomy-registry", "--check", "--out-dir", str(out_dir)])
  assert stale.exit_code == 1
  assert stale.output.count("Taxonomy registry is stale") == 2

  written = runner.invoke(app, ["generate-taxonomy-registry", "--out-dir", str(out_dir)])
  assert written.exit_code == 0, written.output
  assert "k2-ab-2024-09-12.json (1078 concepts, 21 tuples)" in written.output
  assert "k3-ab-2021-10-31.json (1989 concepts, 53 tuples)" in written.output
  assert (out_dir / "k2-ab-2024-09-12.json").read_text(encoding="utf-8") == registry_json
  assert (out_dir / "k3-ab-2021-10-31.json").read_text(encoding="utf-8") == k3_registry_json

  current = runner.invoke(app, ["generate-taxonomy-registry", "--check", "--out-dir", str(out_dir)])
  assert current.exit_code == 0
  assert "Taxonomy registries are up to date." in current.output

  (out_dir / "k3-ab-2021-10-31.json").write_text(k3_registry_json.replace('"abstract": true', '"abstract": false', 1), encoding="utf-8")
  one_stale = runner.invoke(app, ["generate-taxonomy-registry", "--check", "--out-dir", str(out_dir)])
  assert one_stale.exit_code == 1
  assert one_stale.output.count("Taxonomy registry is stale") == 1
  assert "k3-ab-2021-10-31.json" in one_stale.output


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
    ({"Okänd flik": [_HEADER]}, 'Unknown sheet "Okänd flik" in element list: add it to K2_SHEET_SECTIONS'),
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


def test_zip_text_requires_the_entry_in_the_package(tmp_path: Path) -> None:
  empty = tmp_path / "package.zip"
  with zipfile.ZipFile(empty, "w") as zf:
    zf.writestr("other.xsd", "")
  with zipfile.ZipFile(empty) as zf, pytest.raises(TaxonomyError, match="se-comp-base.xsd missing from taxonomy package"):
    _zip_text(zf, "se-comp-base.xsd")
  with pytest.raises(TaxonomyError, match="missing from taxonomy package"):
    taxonomy_registry.build_k2_registry(package_zip=empty)


def test_comp_base_carries_enumerations_of_its_string_types() -> None:
  xsd = """
    <xsd:complexType name="RollTyp"><xsd:simpleContent><xsd:restriction base="xbrli:stringItemType">
      <xsd:enumeration value="Styrelseledamot"/>
      <xsd:enumeration value="Verkställande direktör" />
    </xsd:restriction></xsd:simpleContent></xsd:complexType>
    <xsd:complexType name="FriTyp"><xsd:simpleContent/></xsd:complexType>
    <xsd:element name="Roll" type="se-comp-base:RollTyp" substitutionGroup="xbrli:item" xbrli:periodType="duration"/>
    <xsd:element name="Fri" type="se-comp-base:FriTyp" substitutionGroup="xbrli:item" xbrli:periodType="instant"/>
    <xsd:element name="Grupp" substitutionGroup="xbrli:tuple" abstract="true"/>
  """
  concepts: dict = {}
  parse_comp_base(xsd, concepts)
  assert concepts["Roll"] == {
    "ns": "se-bol-base",
    "label": "Roll",
    "abstract": False,
    "dataType": "se-comp-base:RollTyp",
    "balance": None,
    "periodType": "duration",
    "kind": "item",
    "sections": ["faststallelseintyg"],
    "enumeration": ["Styrelseledamot", "Verkställande direktör"],
  }
  assert "enumeration" not in concepts["Fri"] and concepts["Fri"]["periodType"] == "instant"
  assert concepts["Grupp"]["kind"] == "tuple" and concepts["Grupp"]["abstract"] is True and concepts["Grupp"]["dataType"] is None


def test_element_decls_read_items_and_tuple_content_models() -> None:
  xsd = """
    <xsd:element name="Item" id="se-gen-base_Item" type="xbrli:monetaryItemType" substitutionGroup="xbrli:item"
      xbrli:periodType="instant" xbrli:balance="debit" abstract="false" nillable="true"/>
    <xsd:element name="Tupel" id="se-gen-base_Tupel" substitutionGroup="xbrli:tuple">
      <xsd:complexType><xsd:sequence>
        <xsd:element ref="se-gen-base:Item" minOccurs="0"/>
        <xsd:element ref="se-cd-base:Other"/>
        <xsd:element name="NoRef"/>
      </xsd:sequence></xsd:complexType>
    </xsd:element>
  """
  decls = parse_element_decls(xsd)
  assert list(decls) == ["Item", "Tupel"]
  item = decls["Item"]
  assert (item.type, item.substitution_group, item.period_type, item.balance, item.abstract) == (
    "xbrli:monetaryItemType",
    "xbrli:item",
    "instant",
    "debit",
    False,
  )
  assert [(m.ref, m.min_occurs) for m in decls["Tupel"].members] == [("se-gen-base:Item", 0), ("se-cd-base:Other", 1)]


def test_standard_labels_take_the_first_standard_role_label_decoded() -> None:
  linkbase = """
    <link:loc xlink:type="locator" xlink:href="se-gen-base.xsd#se-gen-base_A" xlink:label="loc_A"/>
    <link:label xlink:type="resource" xlink:label="lab_A" xlink:role="http://www.xbrl.org/2003/role/label" xml:lang="sv">
      Eget kapital &amp; skulder &#x2013; &lt;summa&gt; &#228;
    </link:label>
    <link:label xlink:type="resource" xlink:label="lab_A2" xlink:role="http://www.xbrl.org/2003/role/label">Andra</link:label>
    <link:label xlink:type="resource" xlink:label="lab_A3" xlink:role="http://www.xbrl.org/2003/role/terseLabel">Kort</link:label>
    <link:labelArc xlink:type="arc" xlink:from="loc_A" xlink:to="lab_A3"/>
    <link:labelArc xlink:type="arc" xlink:from="loc_A" xlink:to="lab_A"/>
    <link:labelArc xlink:type="arc" xlink:from="loc_A" xlink:to="lab_A2"/>
  """
  assert parse_standard_labels(linkbase) == {"se-gen-base_A": "Eget kapital & skulder \u2013 <summa> \u00e4"}


def _spec(**schemas: str) -> taxonomy_registry.PackageRegistrySpec:
  return taxonomy_registry.PackageRegistrySpec(
    taxonomy="t",
    version="v",
    revision="r",
    package_file="p.zip",
    package_root="root/",
    forms={},
    schemas={prefix: {"xsd": xsd, "labels": ""} for prefix, xsd in schemas.items()},
    comp_base_xsd="",
  )


def test_presentation_concepts_resolve_hrefs_against_the_known_schemas() -> None:
  spec = _spec(**{"se-gen-base": "se/common/base/se-gen-base/x.xsd"})
  path = "se/fr/gaap/k3/form/f/presentation.xml"
  linkbase = """
    <link:loc xlink:href="../../../../../common/base/se-gen-base/x.xsd#se-gen-base_A" xlink:label="a"/>
    <link:loc xlink:href="../../../../../common/base/se-gen-base/x.xsd#se-gen-base_A" xlink:label="a2"/>
    <link:loc xlink:href="../../role/se-k3-roles.xsd#role" xlink:label="r"/>
    <link:loc xlink:href="../../../../../common/base/se-gen-base/x.xsd#se-gen-base_B" xlink:label="b"/>
  """
  assert presentation_concepts(linkbase, path, spec) == ["se-gen-base_A", "se-gen-base_B"]
  with pytest.raises(TaxonomyError, match="which is not a known concept schema: add it to the spec"):
    presentation_concepts('<link:loc xlink:href="unknown.xsd#x_A"/>', path, spec)
  with pytest.raises(TaxonomyError, match="id se-cd-base_A does not belong to se-gen-base"):
    presentation_concepts('<link:loc xlink:href="../../../../../common/base/se-gen-base/x.xsd#se-cd-base_A"/>', path, spec)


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
