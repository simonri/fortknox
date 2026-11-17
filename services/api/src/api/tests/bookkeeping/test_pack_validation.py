"""scripts/validate-packs.ts as api.bookkeeping.pack_validation and `api.cli bookkeeping validate-packs`. Accounted ran
the script in CI (`npm run validate:packs`) and had no tests of its own; here the case that validates the real
catalogue is that CI gate, and the others pin each rule on a crafted catalogue.

The BAS 2026 membership rule reads ledger's getBASReference, still a PortStub on this branch: the real-catalogue gate
waits for it (needs_stub), and the other cases pass a lookup in.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping.pack_validation import PROBE_AMOUNTS, validate_packs
from api.bookkeeping.packs import default_root, load_packs
from api.cli.bookkeeping import app
from typer.testing import CliRunner


def every_account(_: str) -> dict[str, Any]:
  return {"account_number": _}


def line(account: str, label: str, side: str, type_: str, amounts: str) -> str:
  return f"  - {{account: '{account}', label: {label}, side: {side}, type: {type_}, {amounts}}}\n"


def write_pack(root: Path, file_slug: str, *, slug: str | None = None, order: int = 1, lines: str | None = None) -> None:
  (root / "packs").mkdir(exist_ok=True)
  body = lines or (
    line("5410", "Kostnad", "debit", "business", "ratio: 0.8")
    + line("2641", "Moms", "debit", "vat", "vat_rate: 0.25")
    + line("1930", "Bank", "credit", "settlement", "ratio: 1")
  )
  (root / "packs" / f"{file_slug}.yaml").write_text(
    f"meta:\n  slug: {slug or file_slug}\n  order: {order}\n  name: Paket {file_slug}\n  category: other\nlines:\n{body}", encoding="utf-8"
  )


class TestRealCatalogue:
  @pytest.mark.needs_stub("api.accounts.service.get_bas_reference")
  def test_the_catalogue_is_valid(self) -> None:
    result = validate_packs()
    assert [(f.file, f.message) for f in result.failures] == []
    assert result.quarantined == []

  def test_the_catalogue_passes_every_rule_but_bas_membership(self) -> None:
    result = validate_packs(bas_lookup=every_account)
    assert len(result.packs) == len(load_packs(default_root()).packs) > 0
    assert [(f.file, f.message) for f in result.failures] == []


class TestRules:
  def test_a_balanced_pack_passes(self, tmp_path: Path) -> None:
    write_pack(tmp_path, "ok-pack")
    result = validate_packs(tmp_path, bas_lookup=every_account)
    assert result.failures == []

  def test_filename_must_equal_the_slug(self, tmp_path: Path) -> None:
    write_pack(tmp_path, "file-name", slug="other-slug")
    result = validate_packs(tmp_path, bas_lookup=every_account)
    assert [(f.file, f.message) for f in result.failures] == [
      ("packs/file-name.yaml", 'filename is "file-name.yaml" but meta.slug is "other-slug": they must match')
    ]

  def test_duplicate_slug_and_order_fail(self, tmp_path: Path) -> None:
    write_pack(tmp_path, "a-pack", slug="same", order=5)
    write_pack(tmp_path, "b-pack", slug="same", order=5)
    messages = [(f.file, f.message) for f in validate_packs(tmp_path, bas_lookup=every_account).failures]
    assert ("packs/a-pack.yaml, packs/b-pack.yaml", 'duplicate meta.slug "same"') in messages
    assert (
      "packs/a-pack.yaml, packs/b-pack.yaml",
      "duplicate meta.order 5. Order is the single source of truth for display order in both the gallery and the docs; a duplicate makes them disagree.",
    ) in messages

  def test_an_account_outside_bas_fails(self, tmp_path: Path) -> None:
    write_pack(tmp_path, "bas-pack")
    result = validate_packs(tmp_path, bas_lookup=lambda account: None if account == "5410" else {"account_number": account})
    assert [f.message for f in result.failures] == [
      'account 5410 ("Kostnad") is not in the BAS 2026 reference chart. A pack may only reference standard accounts.'
    ]

  def test_one_sided_pack_fails(self, tmp_path: Path) -> None:
    write_pack(
      tmp_path,
      "one-side",
      lines=line("5410", "A", "debit", "business", "ratio: 1") + line("5420", "B", "debit", "business", "ratio: 0"),
    )
    messages = [f.message for f in validate_packs(tmp_path, bas_lookup=every_account).failures]
    assert messages[0] == "has only debit lines: a verifikat needs both a debit and a credit side"

  def test_an_unbalanced_pack_reports_the_first_probe_amount(self, tmp_path: Path) -> None:
    write_pack(
      tmp_path,
      "unbalanced",
      lines=line("5410", "A", "debit", "business", "ratio: 1") + line("1930", "B", "credit", "settlement", "ratio: 0.9"),
    )
    messages = [f.message for f in validate_packs(tmp_path, bas_lookup=every_account).failures]
    assert messages == [f"does not balance at {int(PROBE_AMOUNTS[0])} kr: debit 100.00 vs credit 90.00 (difference 10.00)"]

  def test_a_pack_applying_to_zero_fails(self, tmp_path: Path) -> None:
    write_pack(
      tmp_path,
      "zero",
      lines=line("5410", "A", "debit", "business", "ratio: 0") + line("1930", "B", "credit", "settlement", "ratio: 0"),
    )
    messages = [f.message for f in validate_packs(tmp_path, bas_lookup=every_account).failures]
    assert messages == ["applies to zero at 100 kr: every ratio is 0, so the template posts nothing"]

  def test_vat_rounding_balances_at_the_awkward_probe_amounts(self, tmp_path: Path) -> None:
    # 1234.56 at 25 % inclusive VAT: 246.91 VAT plus 987.65 cost (ratio 0.8) is 1234.56, so the sum is exact.
    write_pack(tmp_path, "vat-pack")
    assert validate_packs(tmp_path, bas_lookup=every_account).failures == []

  def test_a_schema_error_is_a_failure(self, tmp_path: Path) -> None:
    write_pack(
      tmp_path,
      "bad",
      lines=line("5410", "A", "debit", "vat", "vat_rate: 0.25, ratio: 1") + line("1930", "B", "credit", "settlement", "ratio: 1"),
    )
    failures = validate_packs(tmp_path, bas_lookup=every_account).failures
    assert [f.file for f in failures] == ["packs/bad.yaml"]
    assert "a vat line must not carry ratio" in failures[0].message


class TestQuarantine:
  def test_a_quarantined_pack_reports_its_semantic_findings_as_warnings(self, tmp_path: Path) -> None:
    write_pack(
      tmp_path,
      "broken",
      lines=line("5410", "A", "debit", "business", "ratio: 1") + line("1930", "B", "credit", "settlement", "ratio: 0.5"),
    )
    result = validate_packs(tmp_path, known_broken={"broken": "pre-existing"}, bas_lookup=every_account)
    assert result.failures == []
    assert [q.message for q in result.quarantined] == ["does not balance at 100 kr: debit 100.00 vs credit 50.00 (difference 50.00)"]

  def test_a_quarantined_pack_that_validates_cleanly_must_be_released(self, tmp_path: Path) -> None:
    write_pack(tmp_path, "now-clean")
    result = validate_packs(tmp_path, known_broken={"now-clean": "was broken", "gone": "no such pack"}, bas_lookup=every_account)
    assert [(f.file, f.message) for f in result.failures] == [
      (
        "packs/now-clean.yaml",
        "is in KNOWN_BROKEN but now validates cleanly. Delete its entry from api/bookkeeping/pack_validation.py: the quarantine list may only shrink.",
      )
    ]

  def test_structural_problems_fail_even_for_a_quarantined_pack(self, tmp_path: Path) -> None:
    write_pack(tmp_path, "renamed", slug="quarantined-slug")
    result = validate_packs(tmp_path, known_broken={"quarantined-slug": "x"}, bas_lookup=every_account)
    assert any("must match" in f.message for f in result.failures)


class TestCommand:
  def test_json_summary_and_exit_code(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.accounts import service as accounts

    monkeypatch.setattr(accounts, "get_bas_reference", every_account)
    write_pack(tmp_path, "a-pack", order=3)
    ok = CliRunner().invoke(app, ["validate-packs", "--json", "--root", str(tmp_path)])
    assert ok.exit_code == 0, ok.output
    assert json.loads(ok.output) == {"packs": 1, "failures": [], "quarantined": []}

    write_pack(tmp_path, "b-pack", slug="other", order=4)
    bad = CliRunner().invoke(app, ["validate-packs", "--json", "--root", str(tmp_path)])
    assert bad.exit_code == 1
    assert json.loads(bad.output)["failures"][0]["file"] == "packs/b-pack.yaml"

  def test_human_output(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.accounts import service as accounts

    monkeypatch.setattr(accounts, "get_bas_reference", every_account)
    write_pack(tmp_path, "a-pack", order=3)
    write_pack(tmp_path, "c-pack", order=7)
    ok = CliRunner().invoke(app, ["validate-packs", "--root", str(tmp_path)])
    assert ok.exit_code == 0
    assert ok.output == "\n✓ Packs valid: 2 pack(s), orders 3-7, all balance at 5 probe amounts (0 quarantined).\n"

    write_pack(tmp_path, "d-pack", order=7)
    bad = CliRunner().invoke(app, ["validate-packs", "--root", str(tmp_path)])
    assert bad.exit_code == 1
    assert "✗ Pack validation failed: 1 problem(s)" in bad.output
    assert "duplicate meta.order 7." in bad.output
