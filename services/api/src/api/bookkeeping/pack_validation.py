"""The CI gate for the konteringspaket catalogue: the port of scripts/validate-packs.ts. The command line is
`uv run python -m api.cli bookkeeping validate-packs [--json]` (api.cli.bookkeeping); the test that validates the real
catalogue (tests/bookkeeping/test_pack_validation.py) is the gate CI runs.

Schema validation alone is not enough. The failure this whole format exists to prevent (seeded reference data that
contradicted what the engine actually books) passes any structural check. So the gate also asserts the things that
make a pack *correct*:

  1. Schema (api.bookkeeping.packs), including the vat_rate / ratio split.
  2. Filename equals meta.slug: the slug is the public lookup key.
  3. Slugs and meta.order are unique. Order is the single source of truth for display order in both the gallery and
     the docs, so a duplicate makes the two surfaces disagree non-deterministically.
  4. Every account exists in the BAS 2026 reference chart.
  5. The pack BALANCES when applied, using the real apply_template() rather than a reimplementation, so the validator
     tests what the product does.
  6. Debit and credit are both present: a template posting only one side can never produce a legal verifikat.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from api.accounts import service as accounts
from api.bookkeeping.packs import LoadedPack, load_packs, pack_to_library_row, sort_packs
from api.bookkeeping.template_library import apply_template
from api.money import js_math_round, to_double

# Amounts a pack is test-applied at. Deliberately awkward so rounding shows up.
PROBE_AMOUNTS: tuple[float, ...] = (100, 1000, 1234.56, 99.99, 3333.33)

# Pre-existing breakage quarantined so a format port stays lossless. These are NOT accepted as correct: a quarantined
# pack's findings are reported as warnings instead of failures, a NEW finding on any pack still fails the build, and
# fixing one requires deleting its entry here (the validator fails if a quarantined pack turns out to be clean, so the
# list can only shrink).
#
# Empty, and that is the point: the four templates ported out of migration 20260413160000 with real defects (an
# unbalanced salary template, and accounts that could not resolve) were fixed rather than accepted.
KNOWN_BROKEN: dict[str, str] = {}


@dataclass(frozen=True, slots=True)
class Failure:
  file: str
  message: str


@dataclass(slots=True)
class PackValidationResult:
  packs: list[LoadedPack]
  failures: list[Failure] = field(default_factory=list)
  quarantined: list[Failure] = field(default_factory=list)


type BasLookup = Callable[[str], Any]
type Fail = Callable[[str], None]


def _fixed2(value: float) -> str:
  """(x).toFixed(2) for the whole-öre values these messages print (never a half-öre tie)."""
  return f"{value:.2f}"


def check_accounts_exist(p: LoadedPack, fail: Fail, bas_lookup: BasLookup) -> None:
  for line in p.pack.lines:
    if not bas_lookup(line.account):
      fail(f'account {line.account} ("{line.label}") is not in the BAS 2026 reference chart. A pack may only reference standard accounts.')


def check_both_sides_present(p: LoadedPack, fail: Fail) -> None:
  sides = list(dict.fromkeys(line.side for line in p.pack.lines))
  if "debit" not in sides or "credit" not in sides:
    fail(f"has only {'/'.join(sides)} lines: a verifikat needs both a debit and a credit side")


def _probe_label(amount: float) -> str:
  """`${amount}` for the probe amounts (integers print without a fraction)."""
  return str(int(amount)) if float(amount).is_integer() else repr(float(amount))


def check_balances(p: LoadedPack, fail: Fail) -> None:
  # The pack's lines as the library row stores them (what applyTemplate receives from p.pack.lines).
  lines = pack_to_library_row(p.pack)["lines"]
  for amount in PROBE_AMOUNTS:
    debit = 0.0
    credit = 0.0
    for applied in apply_template(lines, amount):
      debit += to_double(applied["debit_amount"]) if applied["debit_amount"] else 0
      credit += to_double(applied["credit_amount"]) if applied["credit_amount"] else 0
    # Compare in öre to avoid float noise on the sum itself.
    debit_ore = js_math_round(debit * 100)
    credit_ore = js_math_round(credit * 100)
    if debit_ore != credit_ore:
      fail(
        f"does not balance at {_probe_label(amount)} kr: debit {_fixed2(debit_ore / 100)} vs credit "
        + f"{_fixed2(credit_ore / 100)} (difference {_fixed2((debit_ore - credit_ore) / 100)})"
      )
      return
    if debit_ore == 0:
      fail(f"applies to zero at {_probe_label(amount)} kr: every ratio is 0, so the template posts nothing")
      return


def validate_packs(
  root: Path | str | None = None, *, known_broken: Mapping[str, str] | None = None, bas_lookup: BasLookup | None = None
) -> PackValidationResult:
  """Run every check over the catalogue under `root` (default: the repo's packs/)."""
  quarantine = KNOWN_BROKEN if known_broken is None else known_broken
  lookup = bas_lookup if bas_lookup is not None else accounts.get_bas_reference
  loaded = load_packs(root)
  result = PackValidationResult(packs=loaded.packs, failures=[Failure(e.file, e.message) for e in loaded.errors])
  # Quarantined slugs that produced no finding: their entry is now stale.
  clean_but_quarantined = dict.fromkeys(quarantine)

  # Cross-file uniqueness.
  by_slug: dict[str, list[str]] = {}
  by_order: dict[int, list[str]] = {}

  for p in loaded.packs:
    slug = p.pack.meta.slug
    is_quarantined = slug in quarantine

    # Structural problems always fail, even for a quarantined pack: the quarantine covers accounting content, not a
    # malformed file.
    def fail(m: str, file: str = p.file) -> None:
      result.failures.append(Failure(file, m))

    # Semantic problems (BAS membership, balance) are downgraded for a quarantined pack and recorded instead.
    def semantic_fail(m: str, file: str = p.file, slug: str = slug, is_quarantined: bool = is_quarantined) -> None:
      if is_quarantined:
        clean_but_quarantined.pop(slug, None)
        result.quarantined.append(Failure(file, m))
      else:
        result.failures.append(Failure(file, m))

    if p.file_slug != slug:
      fail(f'filename is "{p.file_slug}.yaml" but meta.slug is "{slug}": they must match')
    by_slug.setdefault(slug, []).append(p.file)
    by_order.setdefault(p.pack.meta.order, []).append(p.file)

    check_accounts_exist(p, semantic_fail, lookup)
    check_both_sides_present(p, semantic_fail)
    check_balances(p, semantic_fail)

  for slug, files in by_slug.items():
    if len(files) > 1:
      result.failures.append(Failure(", ".join(files), f'duplicate meta.slug "{slug}"'))
  for order, files in by_order.items():
    if len(files) > 1:
      result.failures.append(
        Failure(
          ", ".join(files),
          f"duplicate meta.order {order}. Order is the single source of truth for display order "
          + "in both the gallery and the docs; a duplicate makes them disagree.",
        )
      )

  # A quarantined pack that no longer produces a finding must be released, or the list silently grows stale and stops
  # meaning anything.
  for slug in clean_but_quarantined:
    if any(p.pack.meta.slug == slug for p in loaded.packs):
      result.failures.append(
        Failure(
          f"packs/{slug}.yaml",
          "is in KNOWN_BROKEN but now validates cleanly. Delete its entry from " + "api/bookkeeping/pack_validation.py: the quarantine list may only shrink.",
        )
      )
  return result


def summary_json(result: PackValidationResult) -> dict[str, Any]:
  """The `--json` document: {packs, failures, quarantined}."""
  return {
    "packs": len(result.packs),
    "failures": [{"file": f.file, "message": f.message} for f in result.failures],
    "quarantined": [{"file": q.file, "message": q.message} for q in result.quarantined],
  }


def success_line(result: PackValidationResult) -> str:
  ordered = sort_packs(result.packs)
  first = ordered[0].pack.meta.order if ordered else "undefined"
  last = ordered[-1].pack.meta.order if ordered else "undefined"
  return (
    f"\n✓ Packs valid: {len(result.packs)} pack(s), orders {first}-{last}, all balance at "
    + f"{len(PROBE_AMOUNTS)} probe amounts ({len(result.quarantined)} quarantined)."
  )
