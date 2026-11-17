"""Ports of src/lib/packs/__tests__: schema.test.ts (15 cases), port-is-lossless.test.ts (8), reverse-charge-basis.test.ts
(4) against api.bookkeeping.packs, over the real catalogue in the repo's packs/ (copied verbatim by bookkeeping.api.01).

The seeded fixture (fixtures/seeded-system-templates.json) is Accounted's, copied verbatim: the JSONB a Postgres with
all migrations applied held for the 26 system templates.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping.packs import PackLineSchema, PackSchema, default_root, is_pack_slug, load_packs, pack_to_library_row, sort_packs
from api.common.zod import safe_parse

VALID_LINE: dict[str, Any] = {"account": "5010", "label": "Lokalhyra", "side": "debit", "type": "business", "ratio": 1.0}
VALID_PACK: dict[str, Any] = {
  "meta": {"slug": "lokalhyra", "order": 1, "name": "Lokalhyra", "description": "Månadshyra för kontorslokal.", "category": "other", "entity_type": "all"},
  "lines": [VALID_LINE, {**VALID_LINE, "account": "1930", "label": "Företagskonto", "side": "credit", "type": "settlement"}],
}


def ok(schema: Any, raw: Any) -> bool:
  return safe_parse(schema, raw).success


class TestPackSchema:
  def test_accepts_a_well_formed_pack(self) -> None:
    assert ok(PackSchema, VALID_PACK)

  def test_rejects_an_unknown_top_level_key_so_typos_surface_instead_of_being_ignored(self) -> None:
    assert not ok(PackSchema, {**VALID_PACK, "calculators": ["pm_moms"]})

  def test_rejects_an_unknown_line_key(self) -> None:
    assert not ok(PackSchema, {**VALID_PACK, "lines": [{**VALID_LINE, "deductibility": "full"}, VALID_PACK["lines"][1]]})

  def test_requires_at_least_two_lines_one_cannot_balance(self) -> None:
    assert not ok(PackSchema, {**VALID_PACK, "lines": [VALID_LINE]})


class TestAccountNumbersGoThroughTheSharedInvariant:
  def test_rejects_a_non_four_digit_account(self) -> None:
    for bad in ("501", "50100", "abcd", ""):
      assert not ok(PackLineSchema, {**VALID_LINE, "account": bad}), bad

  def test_rejects_a_numeric_account_bas_numbers_are_strings(self) -> None:
    assert not ok(PackLineSchema, {**VALID_LINE, "account": 5010})


class TestTheVatRateRatioSplit:
  def test_requires_vat_rate_on_a_vat_line(self) -> None:
    result = safe_parse(PackLineSchema, {"account": "2641", "label": "Ingående moms", "side": "debit", "type": "vat"})
    assert not result.success
    assert result.error is not None
    assert [(i.path, i.message) for i in result.error.issues] == [(["vat_rate"], "a vat line must carry vat_rate")]

  def test_rejects_ratio_on_a_vat_line(self) -> None:
    raw = {"account": "2641", "label": "Ingående moms", "side": "debit", "type": "vat", "vat_rate": 0.25, "ratio": 1.0}
    assert not ok(PackLineSchema, raw)

  def test_requires_ratio_on_business_and_settlement_lines(self) -> None:
    for kind in ("business", "settlement"):
      assert not ok(PackLineSchema, {"account": "5010", "label": "X", "side": "debit", "type": kind}), kind

  def test_rejects_vat_rate_on_a_business_line(self) -> None:
    assert not ok(PackLineSchema, {**VALID_LINE, "vat_rate": 0.25})

  def test_accepts_a_correct_vat_line(self) -> None:
    assert ok(PackLineSchema, {"account": "2641", "label": "Ingående moms", "side": "debit", "type": "vat", "vat_rate": 0.25})


class TestSlugRule:
  def test_accepts_lowercase_kebab_case(self) -> None:
    for good in ("lokalhyra", "eu-tjanster-b2b", "moms-25"):
      assert is_pack_slug(good), good

  def test_rejects_anything_that_would_break_a_url_or_a_lookup(self) -> None:
    for bad in ("Lokalhyra", "lokal_hyra", "lokal hyra", "-lokal", "lokal-", "lokal--hyra", "lokalhyrå"):
      assert not is_pack_slug(bad), bad

  def test_is_enforced_by_the_schema(self) -> None:
    assert not ok(PackSchema, {**VALID_PACK, "meta": {**VALID_PACK["meta"], "slug": "Not A Slug"}})


class TestMetaOrder:
  def test_must_be_a_positive_integer(self) -> None:
    for bad in (0, -1, 1.5):
      assert not ok(PackSchema, {**VALID_PACK, "meta": {**VALID_PACK["meta"], "order": bad}}), bad


# ── port-is-lossless.test.ts ────────────────────────────────────────────────────────────────────────────────────────

# Packs that deliberately no longer match what migration 20260413160000 seeds (slug -> the name it carried in the seed;
# the TS lists each fix's reason).
INTENTIONAL_DIVERGENCES: dict[str, str] = {
  "loneutbetalning": "Löneutbetalning",
  "periodiseringsfond-avsattning-ab": "Periodiseringsfond avsättning (AB)",
  "periodiseringsfond-aterforing-ab": "Periodiseringsfond återföring (AB)",
  "preliminar-f-skatt-ef": "Preliminär F-skatt (EF)",
  "inkop-eu-varor-omvand-moms-25": "Inköp EU-varor, omvänd moms 25%",
  "inkop-eu-tjanster-omvand-moms-25": "Inköp EU-tjänster, omvänd moms 25%",
  "representation-avdragsgill-25-moms": "Representation (avdragsgill, 25% moms)",
}

SEEDED: list[dict[str, Any]] = json.loads((Path(__file__).parent / "fixtures" / "seeded-system-templates.json").read_text(encoding="utf-8"))


def _js(value: Any) -> Any:
  """JSON.parse gave the TS one number type: 1.0 is 1."""
  if isinstance(value, float) and value.is_integer():
    return int(value)
  return value


def canonical(t: dict[str, Any]) -> str:
  """Compare by value: jsonb does not preserve key order, so neither do we."""
  return json.dumps(
    {
      "name": t["name"],
      "description": t["description"],
      "category": t["category"],
      "entity_type": t["entity_type"],
      "lines": [{k: _js(v) for k, v in sorted(line.items())} for line in t["lines"]],
    },
    ensure_ascii=False,
  )


ROOT = default_root()


class TestPackCatalogueIsALosslessPortOfTheSeededSystemTemplates:
  def test_every_pack_file_parses_and_passes_the_schema(self) -> None:
    loaded = load_packs(ROOT)
    assert loaded.errors == [], "\n".join(f"{e.file}: {e.message}" for e in loaded.errors)
    assert len(loaded.packs) > 0

  def test_reproduces_the_seeded_templates_exactly_except_where_we_deliberately_fixed_one(self) -> None:
    packs = load_packs(ROOT).packs
    unchanged = [p for p in packs if p.pack.meta.slug not in INTENTIONAL_DIVERGENCES]
    changed_names = set(INTENTIONAL_DIVERGENCES.values())
    from_packs = sorted(canonical(pack_to_library_row(p.pack)) for p in unchanged)
    from_db = sorted(canonical(t) for t in SEEDED if t["name"] not in changed_names)
    assert len(from_packs) == len(from_db)
    assert from_packs == from_db

  def test_every_declared_divergence_actually_diverges_so_the_list_cannot_go_stale(self) -> None:
    packs = load_packs(ROOT).packs
    by_name = {t["name"]: canonical(t) for t in SEEDED}
    for slug, seeded_name in INTENTIONAL_DIVERGENCES.items():
      pack = next((p for p in packs if p.pack.meta.slug == slug), None)
      assert pack is not None, f"{slug} is in INTENTIONAL_DIVERGENCES but no such pack exists"
      seeded_form = by_name.get(seeded_name)
      assert seeded_form is not None, f'no seeded template named "{seeded_name}"'
      assert canonical(pack_to_library_row(pack.pack)) != seeded_form, f"{slug} is listed as diverging but matches the seed: remove its entry"

  def test_covers_all_26_seeded_templates_none_added_and_none_dropped(self) -> None:
    packs = load_packs(ROOT).packs
    assert len(packs) == len(SEEDED)
    assert len(packs) == 26

  def test_preserves_shipped_swedish_text_verbatim_em_dashes_included(self) -> None:
    packs = load_packs(ROOT).packs
    pack_text = "\n".join(f"{p.pack.meta.name} {p.pack.meta.description}" for p in packs)
    db_text = "\n".join(f"{t['name']} {t['description']}" for t in SEEDED)
    assert pack_text.count("—") == db_text.count("—")
    assert pack_text.count("—") > 0


class TestCatalogueInvariants:
  def test_has_a_unique_slug_per_pack_matching_its_filename(self) -> None:
    packs = load_packs(ROOT).packs
    slugs = [p.pack.meta.slug for p in packs]
    assert len(set(slugs)) == len(slugs)
    for p in packs:
      assert p.file_slug == p.pack.meta.slug

  def test_has_a_unique_meta_order_so_gallery_and_docs_can_never_disagree(self) -> None:
    orders = [p.pack.meta.order for p in load_packs(ROOT).packs]
    assert len(set(orders)) == len(orders)

  def test_sorts_deterministically_by_meta_order(self) -> None:
    ordered = [p.pack.meta.order for p in sort_packs(load_packs(ROOT).packs)]
    assert ordered == sorted(ordered)


# ── reverse-charge-basis.test.ts ────────────────────────────────────────────────────────────────────────────────────

# Fictitious output-VAT accounts that mark a purchase-side reverse-charge pack.
FIKTIV_OUTPUT_VAT = {"2614", "2624", "2634"}
# isBasisAccount's range: 44xx/45xx, the ruta 20-24 inputs.
BASIS_ACCOUNT_RE = re.compile(r"^4[45][0-9]{2}\Z")


def reverse_charge_packs() -> list[Any]:
  return [p for p in load_packs(ROOT).packs if any(line.account in FIKTIV_OUTPUT_VAT for line in p.pack.lines)]


class TestReverseChargePacksFeedMomsdeklarationRuta20To24:
  def test_catalogue_loads(self) -> None:
    assert load_packs(ROOT).errors == []

  def test_the_catalogue_actually_contains_reverse_charge_purchase_packs(self) -> None:
    assert len(reverse_charge_packs()) >= 2

  @pytest.mark.parametrize(("slug", "account"), [("inkop-eu-varor-omvand-moms-25", "4515"), ("inkop-eu-tjanster-omvand-moms-25", "4535")])
  def test_books_its_cost_on_basis_account(self, slug: str, account: str) -> None:
    pack = next((p for p in load_packs(ROOT).packs if p.pack.meta.slug == slug), None)
    assert pack is not None
    business = [line for line in pack.pack.lines if line.type == "business"]
    assert len(business) == 1
    assert business[0].account == account
    assert business[0].side == "debit"

  def test_every_reverse_charge_purchase_pack_books_its_business_debit_on_a_44xx_45xx_basis_account(self) -> None:
    for p in reverse_charge_packs():
      for line in (ln for ln in p.pack.lines if ln.type == "business" and ln.side == "debit"):
        assert BASIS_ACCOUNT_RE.match(line.account), f"{p.pack.meta.slug}: business debit on {line.account} never reaches ruta 20-24"
