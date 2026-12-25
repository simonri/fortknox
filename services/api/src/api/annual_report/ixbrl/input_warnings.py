"""Warnings build_ixbrl_input raises about facts that only arrive after a version is locked: the signatures and the årsstämma
(src/lib/bokslut/ixbrl/input-warnings.ts). A locked version freezes its warnings with its content, so once those facts are put on
top (version_ixbrl.py) the matching warnings go too; otherwise the validation of a fully signed report still says it is
unsigned."""

from collections.abc import Iterable

NO_SIGNERS_WARNING = (
  "Inga underskrifter är registrerade: årsredovisningen måste skrivas under av styrelsen (och ev. VD) innan inlämning (kontrollera-kod 1107/1201)."
)
NOT_ALL_SIGNED_WARNING = "Alla underskriftsförfrågningar är inte signerade ännu."
AGM_DATE_MISSING_WARNING = "Datum för årsstämma saknas: fastställelseintyget kan inte fyllas i (kontrollera-kod 1103)."
AGM_DECISION_MISSING_WARNING = "Årsstämmans beslut om resultatdisposition saknas i fastställelseintyget."

# The PDF model's own notice about a missing AGM date (build_data.py), carried into the input.
_PDF_AGM_DATE_MISSING = ("Datum för årsstämma saknas. ", "Datum för föreningsstämma saknas. ")


def without_signature_warnings(warnings: Iterable[str]) -> list[str]:
  return [warning for warning in warnings if warning not in (NO_SIGNERS_WARNING, NOT_ALL_SIGNED_WARNING)]


def without_agm_warnings(warnings: Iterable[str], *, date: bool, decision: bool) -> list[str]:
  """`date` and `decision`: whether the AGM's date and its decision are recorded."""
  return [
    warning
    for warning in warnings
    if not (date and (warning == AGM_DATE_MISSING_WARNING or warning.startswith(_PDF_AGM_DATE_MISSING)))
    and not (decision and warning == AGM_DECISION_MISSING_WARNING)
  ]
