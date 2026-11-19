"""Counterpart resolver, the decision: one alias row per string, planned from whatever the pass, the directory, a
document and the model produced (port of src/lib/parties/resolver/plan.ts, ported early by parties.api.01).

The order is survivorship: a giro number or a legal-form name in the text, then a document that names the supplier,
then the shared directory, then the model. Each source carries the confidence it has earned, and the confidence sets
the band:

  link       >= 0.80  shown as the counterpart
  tentative  >= 0.60  shown with "läst ur texten" and a one-click "inte samma"
  nil        <  0.60  nothing named; the cleansed text shows, muted

Pure: no IO, so the whole ladder is testable on strings.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from api.money import js_math_round
from api.parties.resolver.model_reading import ModelReading, ReadingKind
from api.parties.resolver.preclean import Precleaned

type AliasBand = Literal["link", "tentative", "nil"]
type AliasSource = Literal["anchor", "ledger", "directory", "document", "model", "rule", "person"]
type AliasKind = ReadingKind

LINK_THRESHOLD = 0.8
TENTATIVE_THRESHOLD = 0.6


@dataclass(slots=True)
class DirectoryHit:
  name: str
  kind: str
  confidence: float
  country: str | None = None
  what: str | None = None
  rail: str | None = None
  # The party in this company's register that already carries this name, if any.
  party_id: str | None = None
  # The hit came from a giro number, the strongest anchor there is.
  via_giro: bool = False


@dataclass(slots=True)
class DocumentHit:
  supplier_name: str
  party_id: str | None = None
  country: str | None = None


@dataclass(frozen=True, slots=True)
class RegisterMatch:
  party_id: str
  name: str


@dataclass(frozen=True, slots=True)
class IdentityHit:
  """A giro number in the text that the company's own register already knows."""

  party_id: str
  name: str


@dataclass(frozen=True, slots=True)
class LedgerHit:
  """A party of the company's own whose vouchers carry this text already."""

  party_id: str
  name: str
  # A confirmed party is a person's decision; a suggestion is the ledger grouping's.
  confirmed: bool


@dataclass(slots=True)
class AliasDecision:
  alias_key: str
  sample_text: str
  party_id: str | None
  display_name: str | None
  kind: str
  rail: str | None
  country: str | None
  what: str | None
  source: AliasSource
  confidence: float
  band: AliasBand
  model: str | None
  verified: bool
  # The medium-band reading should go through the verify pass before storing.
  needs_verify: bool

  def to_dict(self) -> dict[str, Any]:
    return {
      "aliasKey": self.alias_key,
      "sampleText": self.sample_text,
      "partyId": self.party_id,
      "displayName": self.display_name,
      "kind": self.kind,
      "rail": self.rail,
      "country": self.country,
      "what": self.what,
      "source": self.source,
      "confidence": self.confidence,
      "band": self.band,
      "model": self.model,
      "verified": self.verified,
      "needsVerify": self.needs_verify,
    }


@dataclass(slots=True)
class PlanInput:
  pre: Precleaned
  identity: IdentityHit | None = None
  ledger: LedgerHit | None = None
  directory: DirectoryHit | None = None
  document: DocumentHit | None = None
  # Candidates offered to the model, by id, so a pick resolves to a party.
  candidates_by_id: Mapping[str, RegisterMatch] = field(default_factory=dict)
  model: ModelReading | None = None
  verify: Literal["yes", "no", "unsure"] | None = None


def band_for(confidence: float) -> AliasBand:
  if confidence >= LINK_THRESHOLD:
    return "link"
  if confidence >= TENTATIVE_THRESHOLD:
    return "tentative"
  return "nil"


def _round3(n: float) -> float:
  # Math.round(n * 1000) / 1000 in doubles.
  return js_math_round(n * 1000) / 1000


_NO_COUNTERPART_LABELS = frozenset({"payroll", "adjustment", "category"})
_KIND_FOR_LABEL = {"payroll": "payroll", "adjustment": "transfer", "category": "category", "authority": "authority", "bank": "bank", "intermediary": "rail"}


def _kind_for_label(label: str) -> str:
  return _KIND_FOR_LABEL.get(label, "unsure")


def _decision(pre: Precleaned, **values: Any) -> AliasDecision:
  base = {
    "alias_key": pre.alias_key,
    "sample_text": pre.raw[:500],
    "rail": pre.rail,
    "country": pre.country,
    "model": None,
    "verified": False,
    "needs_verify": False,
  }
  return AliasDecision(**{**base, **values})


def plan_alias(i: PlanInput) -> AliasDecision:
  pre = i.pre

  # 1. A giro number the register already knows: the company's own record wins.
  if i.identity:
    return _decision(
      pre,
      party_id=i.identity.party_id,
      display_name=i.identity.name,
      what=None,
      kind="authority" if pre.label == "authority" else "invoice_supplier",
      source="anchor",
      confidence=0.98,
      band="link",
    )

  # 2. A document named the supplier: the receipt outranks every reading.
  if i.document and i.document.supplier_name:
    return _decision(
      pre,
      party_id=i.document.party_id,
      display_name=i.document.supplier_name,
      what=None,
      kind="invoice_supplier",
      country=i.document.country if i.document.country is not None else pre.country,
      source="document",
      confidence=0.95,
      band="link",
    )

  # 3. The company booked this text before, under a party of its own. A suggested party is skipped when the
  # classifier says the text names no counterpart, so a salary line never lands on a "Lön Jakob" suggestion.
  if i.ledger and (i.ledger.confirmed or pre.label not in _NO_COUNTERPART_LABELS):
    lg = i.ledger
    return _decision(
      pre,
      party_id=lg.party_id,
      display_name=lg.name,
      what=None,
      kind="authority" if pre.label == "authority" else "merchant",
      source="ledger",
      confidence=0.96 if lg.confirmed else 0.9,
      band="link",
    )

  # 4. A giro number or the directory settles the brand, before the classifier's label.
  if i.directory:
    d = i.directory
    return _decision(
      pre,
      party_id=d.party_id,
      display_name=d.name,
      what=d.what,
      kind=d.kind,
      rail=d.rail if d.rail is not None else pre.rail,
      country=d.country if d.country is not None else pre.country,
      source="anchor" if d.via_giro else "directory",
      confidence=_round3(d.confidence),
      band=band_for(d.confidence),
    )

  # 5. The classifier says the text names no counterpart at all.
  if pre.label in _NO_COUNTERPART_LABELS:
    return _decision(pre, party_id=None, display_name=None, what=None, kind=_kind_for_label(pre.label), source="anchor", confidence=0.9, band="nil")

  # 6. A legal-form name written in the text ("Dustin Sverige AB").
  if pre.legal_name:
    return _decision(
      pre,
      party_id=None,
      display_name=pre.legal_name.name,
      what=None,
      kind="authority" if pre.label == "authority" else "merchant",
      country=pre.legal_name.country if pre.legal_name.country is not None else pre.country,
      source="anchor",
      confidence=0.9,
      band="link",
    )

  # 7. The model's reading, with the candidate it picked when it picked one.
  m = i.model
  if m and (m.counterpart or m.pick):
    picked = i.candidates_by_id.get(m.pick) if m.pick else None
    confidence = 0.85 if m.confidence == "high" else 0.65 if m.confidence == "medium" else 0.45
    if picked:
      confidence = max(confidence, 0.85)
    verified = False
    if i.verify == "yes" and confidence < LINK_THRESHOLD:
      confidence = 0.8
      verified = True
    elif i.verify == "no":
      confidence = min(confidence, 0.45)
      verified = True
    kind = ("authority" if pre.label == "authority" else "merchant") if m.kind == "unsure" else m.kind
    return _decision(
      pre,
      party_id=picked.party_id if picked else None,
      display_name=picked.name if picked else m.counterpart,
      what=m.what,
      kind=kind,
      rail=m.rail if m.rail is not None else pre.rail,
      country=m.country if m.country is not None else pre.country,
      source="model",
      confidence=_round3(confidence),
      band=band_for(confidence),
      model=m.model,
      verified=verified,
      needs_verify=not verified and TENTATIVE_THRESHOLD <= confidence < LINK_THRESHOLD,
    )

  # 8. Only the rail was named: the rail is what the company sees.
  if pre.rail and not pre.sub_merchant:
    return _decision(pre, party_id=None, display_name=pre.rail, what=None, kind="rail", source="anchor", confidence=0.8, band="link")

  # 9. Nothing named. The cleansed text shows, muted.
  return _decision(
    pre,
    party_id=None,
    display_name=None,
    what=None,
    kind=m.kind if m else _kind_for_label(pre.label),
    source="model" if m else "anchor",
    confidence=0.4 if m else 0.3,
    band="nil",
    model=m.model if m else None,
  )


__all__ = ["AliasDecision", "DirectoryHit", "DocumentHit", "IdentityHit", "LedgerHit", "PlanInput", "RegisterMatch", "band_for", "plan_alias"]
