"""The momskod the source system has on each account, as a suggestion on its mapping (the server's part of
src/lib/import/account-vat-treatment.ts).

SIE4 carries no VAT code, so apply_source_vat_codes runs after the provider's chart was fetched next to the SIE export. The
rest of the file (the suggestions from the chart and the account labels, and the user's review) runs in the mapping step:
apps/web/src/lib/import/account-vat-treatment.ts, which also reads a chart file with its own applySourceVatCodes."""

from collections.abc import Callable, Mapping, Sequence

from api.bookkeeping.vat_entries import RC_BASIS_BOXES, is_reverse_charge_basis_account
from api.common.js_json import js_to_number
from api.common.zod import js_trim
from api.sie.account_mapper import AccountMapping
from api.sie.rc_basis_pairs import RcBasisPairFinding, rc_basis_pair_finding
from api.vat.account_vat_treatment import AccountVatTreatment, default_rate_for_vat_treatment, resolve_vat_treatment_ruta, vat_rate_from_label

# Treatments whose one box covers 25, 12 and 6 %: the rate rides on the account label or a source chart code.
_RATE_NOT_FIXED_BY_BOX = frozenset({"own_use", "import_goods"})


def _account_class(account: str) -> float:
  return js_to_number(account[:1])


def vat_rate_comes_from_label(treatment: AccountVatTreatment, account_class: float) -> bool:
  """vatRateComesFromLabel: whether the suggested rate is read off the account label rather than fixed by the treatment.
  True for a reverse charge on a purchase account too, where the acquisition rate is a number the treatment does not
  determine. Everywhere else default_rate_for_vat_treatment is authoritative, also where it answers None."""
  return treatment in _RATE_NOT_FIXED_BY_BOX or (account_class >= 4 and treatment.startswith("reverse_charge"))


def _suggested_rate(treatment: AccountVatTreatment, account_class: float, source_name: str) -> float | None:
  """providerSuggestedRate: a reverse-charge code names the ruta the basis feeds, never the acquisition rate; the label is
  the only place the 12 % and 6 % purchase accounts say so (Fortnox 4516 and 4515 share IVEU)."""
  from_label = vat_rate_from_label(source_name) if vat_rate_comes_from_label(treatment, account_class) else None
  return default_rate_for_vat_treatment(treatment, account_class) if from_label is None else from_label


def _reports_rc_basis(account: str, treatment: AccountVatTreatment | None) -> bool:
  """reportsRcBasis: whether a debit on the account reports a reverse-charge basis in ruta 20-24 under its momskod; without
  one it reports only as a BAS basis account."""
  if not treatment:
    return is_reverse_charge_basis_account(account)
  ruta = resolve_vat_treatment_ruta(treatment, _account_class(account), account)
  return ruta is not None and ruta["box"] in RC_BASIS_BOXES


def _ruled_out_by_rc_basis_pair(mapping: AccountMapping, treatment: AccountVatTreatment, finding: RcBasisPairFinding | None) -> bool:
  """ruledOutByRcBasisPair: a reverse-charge momskod that would count the basis twice, in a file that ends on the pair, so
  the periods still to be declared report through the pair. Where the file ends on the account's own basis the momskod stays
  the suggestion, and the mapping step warns."""
  return finding is not None and finding["latest"] and _reports_rc_basis(mapping["sourceAccount"], treatment)


def apply_source_vat_codes(
  mappings: Sequence[AccountMapping], codes_by_account: Mapping[str, str], translate: Callable[[str, str], AccountVatTreatment | None]
) -> list[AccountMapping]:
  """applySourceVatCodes: the source system's verbatim code (`providerVatCode`) and its translation
  (`providerVatTreatment`, None when the code has no equivalent there) on each identity mapping of classes 3-6. A remapped
  account gets the target's treatment, and the other classes carry none.

  The translation is a SUGGESTION: it still needs the row's confirm, because a reviewed row is written onto an existing chart
  account and the mapping step is skipped when nothing needs review. A code the user never saw must not overwrite a
  treatment they cleared.

  A row the user answered in this step (reviewed AND required) is never touched. One the company chart answered (reviewed,
  not required) is re-opened only where the file names another treatment: a source system does move a code between fiscal
  years (Spiris swapped 3541 and 3542 between 2022 and 2023). Every row it does not touch is the same object."""
  coded: dict[str, tuple[str, AccountVatTreatment | None] | None] = {}
  by_source: dict[str, AccountMapping] = {}
  for mapping in mappings:
    account = mapping["sourceAccount"]
    by_source[account] = mapping
    account_class = _account_class(account)
    answered = mapping.get("vatTreatmentReviewed") and mapping.get("requiresVatTreatmentReview")
    left_alone = account != mapping["targetAccount"] or account_class < 3 or account_class > 6 or answered
    code = None if left_alone else js_trim(codes_by_account.get(account) or "")
    coded[account] = (code, translate(code, account)) if code else None

  def leg_reports(leg: str) -> bool:
    """A leg the file maps onto itself is judged by the momskod its row lands with, any other by the account it lands on."""
    row = by_source.get(leg)
    if row is None or row["targetAccount"] != leg:
      return _reports_rc_basis((row and row["targetAccount"]) or leg, None)
    named = coded[leg]
    return _reports_rc_basis(leg, (named and named[1]) or row.get("defaultVatTreatment"))

  def applied(mapping: AccountMapping) -> AccountMapping:
    named = coded[mapping["sourceAccount"]]
    if named is None:
      return mapping
    code, treatment = named
    with_facts = {**mapping, "providerVatCode": code, "providerVatTreatment": treatment}
    if treatment is None:
      return with_facts
    ruled_out = _ruled_out_by_rc_basis_pair(mapping, treatment, rc_basis_pair_finding(mapping.get("rcBasisPair"), leg_reports))
    # A settled row records that the file spoke, and is re-opened only where the file disagrees.
    if mapping.get("vatTreatmentReviewed") and (ruled_out or treatment == mapping.get("defaultVatTreatment")):
      return with_facts
    # The vouchers say where the source reported the basis, and the code would count it twice: nothing to suggest (crm#1096).
    return {
      **with_facts,
      "defaultVatTreatment": None if ruled_out else treatment,
      "defaultVatRate": mapping.get("defaultVatRate")
      if ruled_out
      else _suggested_rate(treatment, _account_class(mapping["sourceAccount"]), mapping["sourceName"]),
      "vatTreatmentSuggested": not ruled_out,
      "vatTreatmentReviewed": False,
      "requiresVatTreatmentReview": True,
    }

  return [applied(mapping) for mapping in mappings]
