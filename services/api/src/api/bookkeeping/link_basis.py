"""Why two records are linked, recorded on the link itself (port of src/lib/links/link-basis.ts).

A link row (a bank line on its verifikat, an underlag on its verifikat, a payment on its invoice) used to say THAT two
records belong together, never why: a person picked the pair, a reference matched, an amount-and-date rule matched, an
agent proposed it and a person approved, another system carried it over. The defence against invented matches is
evidence on every link, the link-level counterpart of the decision receipt and of the actor record
(journal_entries.committed_actor_*).

One closed vocabulary for every link table, mirrored by the <table>_link_basis_check constraints (a test keeps the two
equal). New links only: rows written before the columns existed stay NULL, which reads as "not recorded", never as a
guess.

A door names what it knows by itself (a DoorLinkBasis); the request it runs in adds who approved it (link_stamp): inside
a pending-operation approval a person-shaped pairing becomes agent_proposed_user_approved, and on a machine credential
it becomes client_asserted. Precedence when a link could be described two ways: import_carried_over, then
agent_proposed_user_approved, then client_asserted, then the rule_* values, then user_confirmed, user_created,
system_derived.
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from typing import Any, Literal, NotRequired, TypedDict, TypeGuard, cast, get_args

from api.common.link_basis import door_link_basis
from api.common.zod import _UUID_RE, _utf16_len  # the z.string().uuid() pattern, String.length

type RuleLinkBasis = Literal["rule_ocr_reference", "rule_amount_date", "rule_counterparty"]

# In the TS's order, which is the CHECK constraints'.
LinkBasis = Literal[
  # A person picked or confirmed the pair among records that already existed (a suggestion confirmed by a person
  # included: the suggesting rule goes into the evidence).
  "user_confirmed",
  # A person created one side from the other in the same act: booked the verifikat from the bank line, attached the
  # underlag while booking, marked the invoice paid.
  "user_created",
  # A deterministic rule paired existing records on a payment reference (OCR, invoice number) without a person choosing.
  "rule_ocr_reference",
  # A deterministic rule paired existing records on amount and date without a person choosing the pair.
  "rule_amount_date",
  # A deterministic rule paired existing records on the counterparty (name, alias, bankgiro) and amount.
  "rule_counterparty",
  # An agent or API client staged the write as a pending operation and a person approved it.
  "agent_proposed_user_approved",
  # Reserved for grants: an agent acted alone inside a mandate the company granted. No writer sets it yet.
  "agent_autonomous_within_grant",
  # An API key, MCP connector, service account or the in-app agent named the pair and the write committed without a
  # person approving it.
  "client_asserted",
  # The link came over from another system's records (SIE, provider migration, bank file).
  "import_carried_over",
  # The system created one side from the other without anyone choosing the pair: the invoice PDF on its own verifikat, a
  # payment sync, a sandbox seed.
  "system_derived",
]
LINK_BASES: tuple[LinkBasis, ...] = get_args(LinkBasis)

# The bases a writer may name itself. The other three are added by the request scope (link_stamp) or, for
# agent_autonomous_within_grant, by the grant path that does not exist yet.
type DoorLinkBasis = Literal["user_confirmed", "user_created", "import_carried_over", "system_derived"] | RuleLinkBasis

RULE_LINK_BASES: tuple[RuleLinkBasis, ...] = ("rule_ocr_reference", "rule_amount_date", "rule_counterparty")
PERSON_LINK_BASES: tuple[Literal["user_confirmed", "user_created"], ...] = ("user_confirmed", "user_created")

# The bases that do not depend on who approved the write.
type ScopeFreeLinkBasis = Literal["system_derived", "import_carried_over"] | RuleLinkBasis

# The largest serialised evidence the database accepts (link_evidence CHECK).
MAX_LINK_EVIDENCE_BYTES = 2000


def is_link_basis(value: Any) -> TypeGuard[LinkBasis]:
  return isinstance(value, str) and value in LINK_BASES


class LinkEvidence(TypedDict):
  """What a writer saw when it made the link. Small and closed: every field is optional, nothing else is kept, so a
  reader can rely on the shape."""

  # The rule or matcher that paired them: a matcher id such as 'auto_reference', or a mapping rule id.
  rule_id: NotRequired[str]
  # The reference the rule matched on (OCR, invoice number, external payment id).
  reference: NotRequired[str]
  # The matcher's recorded confidence, 0 to 1, when it scores.
  score: NotRequired[float]
  # The decision receipt (suggestion_log row) behind the link, when one exists.
  receipt_id: NotRequired[str]
  # The staged operation whose approval wrote the link.
  pending_operation_id: NotRequired[str]
  # The system the link was carried over from or synced with, e.g. 'stripe', 'sie'.
  source_system: NotRequired[str]


def _text(maximum: int) -> Callable[[Any], bool]:
  # Zod 4.6 measures strings in code points.
  return lambda value: isinstance(value, str) and 1 <= len(value) <= maximum


def _uuid(value: Any) -> bool:
  return isinstance(value, str) and _UUID_RE.match(value) is not None


def _score(value: Any) -> bool:
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool) and isfinite(value) and 0 <= value <= 1


# LinkEvidenceSchema's fields.
_EVIDENCE_FIELDS: dict[str, Callable[[Any], bool]] = {
  "rule_id": _text(120),
  "reference": _text(200),
  "score": _score,
  "receipt_id": _uuid,
  "pending_operation_id": _uuid,
  "source_system": _text(60),
}


class LinkBasisColumns(TypedDict):
  link_basis: str | None
  link_evidence: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class LinkScope:
  """What the request a link is written in says about who acted: the pending operation being approved (None outside an
  approval) and the commit actor's type (None outside any scope)."""

  pending_operation_id: str | None
  actor_type: str | None = None


def resolve_link_basis(door: DoorLinkBasis, evidence: Mapping[str, Any] | None, scope: LinkScope) -> LinkBasisColumns:
  """resolveLinkBasis: the basis a link records, from what the door knows and the scope it ran in.

  - Inside an approval, a person-shaped door (user_confirmed, user_created) becomes agent_proposed_user_approved: the
    pair was staged by an agent or API client and a person approved it.
  - Outside one, a person-shaped door on a machine credential becomes client_asserted (nobody confirmed the pair) and on
    a cron or system scope system_derived (door_link_basis, the rule the SQL link writers share).
  - A rule door stays a rule wherever it runs: the rule chose the pair, and whoever started the run did not see it. A
    door whose pairs a person reviewed one by one names user_confirmed instead, with the rule as evidence.
  - import_carried_over and system_derived describe how the pair arose and stay as named.
  - Inside an approval every basis records the operation as evidence.

  Evidence is validated and capped: a value the schema refuses is dropped field by field rather than failing the write,
  because the link itself is the bookkeeping and the evidence only describes it."""
  raw = dict(evidence or {})
  if scope.pending_operation_id:
    raw["pending_operation_id"] = scope.pending_operation_id
    basis: str | None = "agent_proposed_user_approved" if door in PERSON_LINK_BASES else door
  else:
    basis = door_link_basis(door, scope.actor_type)
  return {"link_basis": basis, "link_evidence": cast(dict[str, Any] | None, clean_evidence(raw))}


def scope_free_link_basis_columns(door: ScopeFreeLinkBasis, evidence: Mapping[str, Any] | None = None) -> LinkBasisColumns:
  """scopeFreeLinkBasisColumns: the columns for code that cannot read the request scope, the ledger kernel. Only bases
  that hold whoever approved the write are accepted, so a kernel writer cannot record a person's pairing without the
  scope; the approving operation is not recorded as evidence on these."""
  return resolve_link_basis(door, evidence, LinkScope(pending_operation_id=None))


def clean_evidence(raw: Mapping[str, Any]) -> LinkEvidence | None:
  """cleanEvidence: the valid fields only, None when nothing is left; never raises."""
  kept = {key: value for key, value in raw.items() if value is not None and key in _EVIDENCE_FIELDS and _EVIDENCE_FIELDS[key](value)}
  if isinstance(kept.get("score"), Decimal):
    kept["score"] = float(kept["score"])
  if not kept:
    return None
  # Every field is bounded, so the whole is far below the cap; the check stays as the contract with the database
  # constraint.
  if _utf16_len(json.dumps(kept, ensure_ascii=False, separators=(",", ":"))) > MAX_LINK_EVIDENCE_BYTES:
    return None
  return cast(LinkEvidence, kept)


@dataclass(frozen=True, slots=True)
class ReadLinkBasis:
  """A link basis as read back from a row: the basis when it is one of the vocabulary, the evidence when it has the
  documented shape. Anything else (a NULL legacy row, a value from a future vocabulary) reads as unknown."""

  basis: LinkBasis | None
  evidence: LinkEvidence | None


def read_link_basis(row: Mapping[str, Any] | None) -> ReadLinkBasis:
  recorded = row or {}
  basis, evidence = recorded.get("link_basis"), recorded.get("link_evidence")
  return ReadLinkBasis(basis=basis if is_link_basis(basis) else None, evidence=clean_evidence(evidence) if isinstance(evidence, Mapping) else None)


def link_basis_for_reconciliation_method(method: str | None) -> Literal["rule_ocr_reference", "user_confirmed", "rule_amount_date"]:
  """linkBasisForReconciliationMethod: the bank reconciliation matcher's methods (transactions.reconciliation_method) as
  link bases. auto_reference matched an OCR or reference token, the others matched amount and date (exact, within days,
  or to the öre)."""
  if method == "auto_reference":
    return "rule_ocr_reference"
  if method == "manual":
    return "user_confirmed"
  return "rule_amount_date"
