"""The frozen facts of a self-billing invoice (självfaktura, crm#1367): port of
src/lib/supplier-invoices/self-billing/snapshot.ts (ported early by purchasing.delta.10).

A buyer that issues the invoice in its supplier's name prints the parties as they were on the day of issue (ML 2023:200
17 kap 24 § p.3-6), the prior agreement and the acceptance procedure (17 kap 15 §). The snapshot freezes them on the
supplier_invoices row (self_billing_snapshot), so the document renders the same every time, whatever later happens to the
supplier card or the company settings. The database refuses to change it afterwards (guard_self_billing_identity).
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from api.common.zod import js_trim

SELF_BILLING_SNAPSHOT_VERSION = 1

_PARTY_FIELDS = ("org_number", "vat_number", "address_line1", "address_line2", "postal_code", "city", "country")
_PAY_TO_FIELDS = ("bankgiro", "plusgiro", "iban", "bic", "clearing_number", "account_number")

type SelfBillingSnapshot = dict[str, Any]


@dataclass(frozen=True, slots=True)
class SelfBillingSnapshotResult:
  """`{ ok: true, snapshot }`, or `{ ok: false, missing }` with every field the snapshot needs and lacks."""

  snapshot: SelfBillingSnapshot | None = None
  missing: list[str] = field(default_factory=list)


def default_self_billing_acceptance_text(agreement_ref: str) -> str:
  """The acceptance clause when the company has written none. It names no objection period of its own: the agreement
  decides that, and inventing one here could contradict it."""
  drawn_up = f"Fakturan är upprättad av köparen genom självfakturering enligt avtal {agreement_ref}."
  approved = "Säljaren har granskat och godkänt fakturan om ingen invändning har lämnats till köparen inom den tid som avtalet anger."
  return f"{drawn_up} {approved}"


def _text(value: Any) -> str | None:
  return (js_trim(value) or None) if isinstance(value, str) else None


def _party(source: Mapping[str, Any], name: Any) -> dict[str, Any]:
  return {"name": _text(name) or "", **{key: _text(source.get(key)) for key in _PARTY_FIELDS}}


def _has_address(party: Mapping[str, Any]) -> bool:
  return bool(party["address_line1"] and party["postal_code"] and party["city"])


def build_self_billing_snapshot(
  *, supplier: Mapping[str, Any], company: Mapping[str, Any], agreement_ref: str, charges_vat: bool, credited: Mapping[str, Any] | None = None
) -> SelfBillingSnapshotResult:
  """Build the snapshot, or name every field ML 17 kap 24 § needs that is missing: both parties' names and addresses
  (p.5-6), the buyer's organisationsnummer, and the seller's momsregistreringsnummer whenever the invoice charges VAT
  (p.3)."""
  seller = _party(supplier, supplier.get("name"))
  buyer = _party(company, company.get("company_name"))
  required = (
    ("seller.name", bool(seller["name"])),
    ("seller.address", _has_address(seller)),
    ("seller.vat_number", not charges_vat or bool(seller["vat_number"])),
    ("buyer.name", bool(buyer["name"])),
    ("buyer.org_number", bool(buyer["org_number"])),
    ("buyer.address", _has_address(buyer)),
  )
  missing = [name for name, present in required if not present]
  if missing:
    return SelfBillingSnapshotResult(missing=missing)

  agreement = js_trim(agreement_ref)
  return SelfBillingSnapshotResult(
    snapshot={
      "v": SELF_BILLING_SNAPSHOT_VERSION,
      "seller": seller,
      "buyer": buyer,
      "pay_to": {key: _text(supplier.get(key)) for key in _PAY_TO_FIELDS},
      "agreement_ref": agreement,
      "acceptance_text": _text(company.get("self_billing_acceptance_text")) or default_self_billing_acceptance_text(agreement),
      "credits": dict(credited) if credited else None,
    }
  )


def _read(stored: Any, texts: tuple[str, ...], nullable: tuple[str, ...] = ()) -> dict[str, Any] | None:
  """The named fields of a stored object, or None when one is missing or of another type."""
  if not isinstance(stored, Mapping):
    return None
  if any(not isinstance(stored.get(key), str) for key in texts):
    return None
  if any(key not in stored or not isinstance(stored[key], str | None) for key in nullable):
    return None
  return {key: stored[key] for key in (*texts, *nullable)}


def read_self_billing_snapshot(stored: Any) -> SelfBillingSnapshot | None:
  """The snapshot as stored, or None when the row does not hold a readable one."""
  if not isinstance(stored, Mapping) or isinstance(stored.get("v"), bool) or stored.get("v") != SELF_BILLING_SNAPSHOT_VERSION or "credits" not in stored:
    return None
  seller = _read(stored.get("seller"), ("name",), _PARTY_FIELDS)
  buyer = _read(stored.get("buyer"), ("name",), _PARTY_FIELDS)
  pay_to = _read(stored.get("pay_to"), (), _PAY_TO_FIELDS)
  texts = _read(stored, ("agreement_ref", "acceptance_text"))
  credited = _read(stored["credits"], ("number", "invoice_date")) if stored["credits"] is not None else None
  if seller is None or buyer is None or pay_to is None or texts is None or (credited is None and stored["credits"] is not None):
    return None
  return {"v": SELF_BILLING_SNAPSHOT_VERSION, "seller": seller, "buyer": buyer, "pay_to": pay_to, **texts, "credits": credited}


def credit_note_self_billing_snapshot(original: Any, credited: Mapping[str, str]) -> SelfBillingSnapshot | None:
  """The snapshot of a credit note for a self-billing invoice: the original's parties, agreement and clause, plus the
  invoice it credits (ML 17 kap 22 §: an unambiguous reference to the original). None when the original's snapshot cannot
  be read."""
  snapshot = read_self_billing_snapshot(original)
  return None if snapshot is None else {**snapshot, "credits": dict(credited)}
