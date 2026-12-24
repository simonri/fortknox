"""Reviewed VAT warnings (src/lib/vat/check-reviews.ts, crm#1171): a person looked at a WARNING of the momsdeklaration
completeness checks for one period and accepted it as booked. The review quiets that warning for that period (the banner, the
stegen counters, gnubok_vat_close_check's blockers) for as long as the figures the finding was computed from stay the same.

Pure; the web view applies reviews over the same declaration payload and gap list, with the same fingerprint, from its copy of
the TS. Storage is check_review_store.py, the mark and withdraw rules check_review_service.py.

What a review can never do:
- touch an ERROR. Errors gate "Skicka" and a review is never attached to one, so the filing gate cannot be talked out of a
  finding. ML 2023:200 wants both halves of a reverse-charge purchase in the declaration, and that is what the ERROR tier
  enforces.
- quiet a check that did not run (RC_BASIS_MISSING while the per-verifikat scan is unavailable): there is nothing to have
  reviewed.
- quiet RC_INPUT_VAT_MISMATCH when there is no deductible input VAT at all: the close check treats that one as a blocker.
- outlive the figures: the fingerprint covers the rutor the finding names and the per-verifikat or per-account facts it was
  computed from, so a new verifikat, a correction or a changed amount brings the warning back.

Findings, the declaration and the gaps ({entryId, rcOutputAccount, rcOutputAmount, missingBasisAmount}) are mappings under
their TS keys, which are the payload's.
"""

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.common.js_json import js_stringify, js_to_number, utf16_sort_key
from api.money import round_ore_double, to_double
from api.reports.vat_declaration_checks import self_assessed_vat_without_any_input_vat

# Bumped when the fingerprint's inputs change; an older review then simply no longer matches.
VAT_CHECK_FINGERPRINT_VERSION = "v1"

type VatCheck = Mapping[str, Any]
type VatCheckReviewSource = Literal["web", "agent"]


class VatCheckReviewInputs(TypedDict):
  """Everything a finding is computed from: the declaration and the per-verifikat gap list, None when the scan has not
  answered or failed."""

  declaration: Mapping[str, Any]
  gaps: Sequence[Mapping[str, Any]] | None


class VatCheckReviewMark(TypedDict):
  reviewed_at: str
  reviewed_by: str
  reviewed_by_label: str | None
  note: str | None
  source: VatCheckReviewSource


class VatCheckReview(VatCheckReviewMark):
  """One stored review, latest per check code (check_review_store.py)."""

  check_code: str
  fingerprint: str


def is_reviewable_vat_check(check: VatCheck, inputs: VatCheckReviewInputs) -> bool:
  """isReviewableVatCheck: whether a person may mark this finding reviewed (see the module docstring)."""
  if check["status"] != "WARNING":
    return False
  if check["code"] == "RC_BASIS_MISSING" and inputs["gaps"] is None:
    return False
  return not (check["code"] == "RC_INPUT_VAT_MISMATCH" and self_assessed_vat_without_any_input_vat(inputs["declaration"]["rutor"]))


def _ore(value: Any) -> float:
  """`Number(value)` rounded to the öre; 0 for anything that is no number."""
  if isinstance(value, str):
    number = js_to_number(value)
  elif isinstance(value, int | float | Decimal):
    number = float(value) if isinstance(value, bool) else to_double(value)
  else:
    return 0.0
  return round_ore_double(number) if math.isfinite(number) else 0.0


def _fingerprint_payload(check: VatCheck, inputs: VatCheckReviewInputs) -> list[Any]:
  """The finding's inputs as one canonical value: same figures, same string, on either door."""
  declaration = inputs["declaration"]
  rutor = declaration["rutor"]
  code = check["code"]
  named = check.get("rutor")
  payload: list[Any] = [
    VAT_CHECK_FINGERPRINT_VERSION,
    code,
    [[ruta, _ore(rutor.get(ruta))] for ruta in sorted(rutor if named is None else named, key=utf16_sort_key)],
  ]
  if code == "RC_BASIS_MISSING":
    by_rate = declaration.get("rcBasisByRate")
    payload.append([_ore(by_rate.get(rate)) for rate in ("r25", "r12", "r6")] if by_rate else None)
    gaps = [[gap["entryId"], gap["rcOutputAccount"], _ore(gap["rcOutputAmount"]), _ore(gap["missingBasisAmount"])] for gap in inputs["gaps"] or []]
    payload.append(sorted(gaps, key=lambda gap: utf16_sort_key(gap[0] + gap[1])))
  if code == "RC_INPUT_VAT_MISMATCH":
    totals = declaration.get("rcInputAccountTotals") or {}
    payload.append([[a, _ore(totals[a].get("debit")), _ore(totals[a].get("credit"))] for a in sorted(totals, key=utf16_sort_key)])
  if code in ("REVENUE_ACCOUNT_WITHOUT_RUTA", "VAT_ACCOUNT_WITHOUT_RUTA"):
    accounts = declaration.get("revenueAccountsWithoutRuta" if code == "REVENUE_ACCOUNT_WITHOUT_RUTA" else "vatAccountsWithoutRuta") or []
    payload.append(sorted(([a["account_number"], _ore(a["amount"])] for a in accounts), key=lambda a: utf16_sort_key(a[0])))
  return payload


_U32 = 0xFFFFFFFF


def _hash64(value: str) -> str:
  """64-bit non-cryptographic string hash (cyrb53's mixing, both 32-bit halves kept), over UTF-16 code units. Change
  detection only: a review that collided would quiet one advisory warning of the reviewer's own company, nothing more."""
  h1, h2 = 0xDEADBEEF, 0x41C6CE57
  units = value.encode("utf-16-le", "surrogatepass")
  for i in range(0, len(units), 2):
    unit = units[i] | units[i + 1] << 8
    h1 = (h1 ^ unit) * 2654435761 & _U32
    h2 = (h2 ^ unit) * 1597334677 & _U32
  h1 = ((h1 ^ h1 >> 16) * 2246822507 ^ (h2 ^ h2 >> 13) * 3266489909) & _U32
  h2 = ((h2 ^ h2 >> 16) * 2246822507 ^ (h1 ^ h1 >> 13) * 3266489909) & _U32
  return f"{h2:08x}{h1:08x}"


def vat_check_fingerprint(check: VatCheck, inputs: VatCheckReviewInputs) -> str:
  """vatCheckFingerprint, `v1:<16 hex>`: what a review stores and is compared against."""
  return f"{VAT_CHECK_FINGERPRINT_VERSION}:{_hash64(js_stringify(_fingerprint_payload(check, inputs)))}"


def apply_vat_check_reviews(checks: Sequence[VatCheck], reviews: Sequence[VatCheckReview], inputs: VatCheckReviewInputs) -> Sequence[VatCheck]:
  """applyVatCheckReviews: attach each stored review to its finding (`review`) when the finding is reviewable and its figures
  are still the reviewed ones. Everything else passes through unchanged, so the filing gate reads the same ERRORs either way."""
  if not reviews:
    return checks
  by_code = {review["check_code"]: review for review in reviews}

  def reviewed(check: VatCheck) -> VatCheck:
    review = by_code.get(check["code"])
    if review is None or not is_reviewable_vat_check(check, inputs) or review["fingerprint"] != vat_check_fingerprint(check, inputs):
      return check
    mark: VatCheckReviewMark = {
      "reviewed_at": review["reviewed_at"],
      "reviewed_by": review["reviewed_by"],
      "reviewed_by_label": review.get("reviewed_by_label"),
      "note": review["note"],
      "source": review["source"],
    }
    return {**check, "review": mark}

  return [reviewed(check) for check in checks]


def unreviewed_vat_checks(checks: Sequence[VatCheck]) -> list[VatCheck]:
  """unreviewedVatChecks: the findings that still ask for attention: every ERROR, and the WARNINGs nobody has reviewed."""
  return [check for check in checks if not check.get("review")]
