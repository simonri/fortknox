"""Which existing customer card a provider customer is, before the migration worker creates a new one (crm#1294, port of
src/extensions/general/arcim-migration/lib/customer-match.ts).

resolve_provider_migration_party adopts an existing customer on its org number only. A hand-made privatperson card keeps
its personnummer encrypted in personal_number and has no org number, so it never matched, and an invoice-only migration
created a second, nearly empty card for every such customer. The card already says who the customer is: the personnummer,
and the provider's own customer number typed into customer_number. The match runs here since the personnummer can only be
read with the application's key. It is recorded as the source customer's mapping (adopt_provider_migration_invoice_party),
which the commit resolves like any earlier one. A source customer that has a mapping is never re-matched."""

import re
import unicodedata
from collections.abc import Awaitable, Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.org_number import party_org_key
from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.customers.protect_personal_number import reveal_stored_customer_personal_number
from api.migration_providers.migration_job_rpc import adopt_provider_migration_invoice_party
from api.money import to_double
from api.vat.vat_number import normalize_vat_number

log = structlog.get_logger("extensions/arcim-migration/customer-match")

_WHITESPACE: Final = js_re(r"\s+")
_VAT_SCHEME: Final = re.compile(r"(^|:)VAT\Z", re.IGNORECASE)
_NOT_WORD: Final = re.compile(r"[\W_]+")


@dataclass(frozen=True)
class PartyFacts:
  """What the source says about one customer, each value already normalised."""

  identity: str | None = None
  """Org number or personnummer, see party_org_key."""
  vat: str | None = None
  number: str | None = None
  """The provider's own customer number (kundnummer), see _source_customer_number."""
  name: str | None = None
  """See customer_name_key."""


@dataclass(frozen=True)
class CustomerCard:
  """An existing customer row, reduced to the keys a match compares."""

  id: str
  identities: tuple[str, ...] = ()
  """Org number and personnummer keys the row holds (0 to 2)."""
  vat: str | None = None
  number: str | None = None
  name: str | None = None


@dataclass(frozen=True)
class PartyCandidate:
  """A source customer seen in one batch, under the id the commit maps it by."""

  source_id: str
  facts: PartyFacts


def customer_name_key(raw: str | None) -> str | None:
  """Case, surrounding and repeated whitespace and Unicode form do not tell two names apart."""
  if not raw:
    return None
  return _WHITESPACE.sub(" ", js_trim(unicodedata.normalize("NFC", raw))).lower() or None


def _vat_key(raw: str | None) -> str | None:
  return normalize_vat_number(raw) or None if raw else None


def _number_key(raw: Any) -> str | None:
  if isinstance(raw, str):
    return js_trim(raw).lower() or None
  if isinstance(raw, int | float | Decimal) and not isinstance(raw, bool):
    return js_number(to_double(raw))
  return None


def party_number(party: Mapping[str, Any]) -> str | None:
  """The org number or personnummer a provider's party states, as it is written there."""
  number = next((i.get("id") for i in party.get("identifications") or [] if i.get("schemeId") == "SE:ORGNR"), None)
  return number or (party.get("legalEntity") or {}).get("companyId") or None


def _party_identity(party: Mapping[str, Any]) -> str | None:
  return party_org_key(party_number(party))


def _party_vat(party: Mapping[str, Any]) -> str | None:
  return _vat_key(next((i.get("id") for i in party.get("identifications") or [] if _VAT_SCHEME.search(i.get("schemeId") or "")), None))


def _source_customer_number(provider: str, raw: Mapping[str, Any] | None) -> str | None:
  """The customer number the user sees in the source system, when the record carries one. Only providers whose field is
  that number: Bokio, Björn Lundén and WINT hand back an internal id, which could only collide with a hand-typed one."""
  if not raw:
    return None
  if provider in ("fortnox", "visma"):
    return _number_key(raw.get("CustomerNumber"))
  if provider == "briox":
    stated = raw.get("customernumber")
    return _number_key(raw.get("customer_number") if stated is None else stated)
  return None


def sales_invoice_party_facts(provider: str, invoice: Mapping[str, Any]) -> PartyFacts:
  """Facts for the customer a sales invoice names."""
  customer = invoice["customer"]
  return PartyFacts(
    identity=_party_identity(customer),
    vat=_party_vat(customer),
    number=_source_customer_number(provider, invoice.get("_raw")),
    name=customer_name_key(customer.get("name")),
  )


def customer_register_facts(provider: str, dto: Mapping[str, Any]) -> PartyFacts:
  """Facts for a customer from the provider's customer register."""
  party = dto["party"]
  number = _source_customer_number(provider, dto.get("_raw"))
  if number is None and provider in ("fortnox", "visma", "briox"):
    number = _number_key(dto.get("customerNumber"))
  return PartyFacts(
    identity=_party_identity(party), vat=_vat_key(dto.get("vatNumber")) or _party_vat(party), number=number, name=customer_name_key(party.get("name"))
  )


type _Predicate = Callable[[CustomerCard, PartyFacts], bool]


def _same_identity(card: CustomerCard, facts: PartyFacts) -> bool:
  return facts.identity is not None and facts.identity in card.identities


def _same_vat(card: CustomerCard, facts: PartyFacts) -> bool:
  return facts.vat is not None and card.vat == facts.vat


def _same_number(card: CustomerCard, facts: PartyFacts) -> bool:
  return facts.number is not None and card.number == facts.number


def _same_name(card: CustomerCard, facts: PartyFacts) -> bool:
  return facts.name is not None and card.name == facts.name


def _identity_conflict(card: CustomerCard, facts: PartyFacts) -> bool:
  """Both state an identity number and they differ: two legal persons."""
  return facts.identity is not None and bool(card.identities) and facts.identity not in card.identities


def _vat_conflict(card: CustomerCard, facts: PartyFacts) -> bool:
  return facts.vat is not None and card.vat is not None and card.vat != facts.vat


def _number_conflict(card: CustomerCard, facts: PartyFacts) -> bool:
  return facts.number is not None and card.number is not None and card.number != facts.number


def _words(name: str) -> set[str]:
  return {word for word in _NOT_WORD.split(name) if len(word) >= 3}


def _names_share_a_word(card: CustomerCard, facts: PartyFacts) -> bool:
  """A customer number is free text on the card. When the user numbered the cards their own way, the same number on
  another customer would pass for a match; a renamed customer still shares a word with itself, two unrelated ones do
  not."""
  return not card.name or not facts.name or not _words(card.name).isdisjoint(_words(facts.name))


def _another_customer_of_the_same_person(card: CustomerCard, facts: PartyFacts) -> bool:
  """An org number and the VAT number made from it name a legal person, not a customer card: the departments of one public
  authority are separate customers under one org number (crm#1398). A card whose customer number and name both differ from
  the source's is another of them, even when it is the only card with that org number: two customers' invoices on one card
  cannot be undone, a card too many can be merged later. The same name keeps the match (crm#1294)."""
  return _number_conflict(card, facts) and not _same_name(card, facts)


@dataclass(frozen=True)
class _Tier:
  matches: _Predicate
  contradicts: _Predicate
  shared: bool = True
  """Whether the tier may answer with a card another source customer already maps to. An identity, VAT or customer number
  names one legal person, so a second source record of that person belongs on the same card. A name names no one."""


_TIERS: Final = (
  _Tier(_same_identity, _another_customer_of_the_same_person),
  _Tier(_same_vat, lambda c, f: _identity_conflict(c, f) or _another_customer_of_the_same_person(c, f)),
  _Tier(lambda c, f: _same_number(c, f) and _names_share_a_word(c, f), lambda c, f: _identity_conflict(c, f) or _vat_conflict(c, f)),
  _Tier(_same_name, lambda c, f: _identity_conflict(c, f) or _vat_conflict(c, f) or _number_conflict(c, f), shared=False),
)
"""Strongest key first. A tier answers only with cards that contradict none of the facts a stronger key would have compared,
so two customers who share a name but not a number stay two customers."""
_NARROWERS: Final = (_same_vat, _same_number, _same_name)


def match_existing_customer(facts: PartyFacts, cards: Sequence[CustomerCard], claimed: AbstractSet[str] = frozenset()) -> str | None:
  """The one existing card these facts identify, or None. Several cards on the same key are told apart by the weaker keys;
  when they still cannot be, the answer is None (a new card), never a guess and never a weaker tier. `claimed` holds the
  cards another source customer already maps to."""
  for index, tier in enumerate(_TIERS):
    found = [card for card in cards if (tier.shared or card.id not in claimed) and not tier.contradicts(card, facts) and tier.matches(card, facts)]
    if not found:
      continue
    for narrow in _NARROWERS[index:]:
      if len(found) == 1:
        break
      found = [card for card in found if narrow(card, facts)] or found
    return found[0].id if len(found) == 1 else None
  return None


def build_customer_cards(rows: Sequence[Mapping[str, Any]]) -> list[CustomerCard]:
  """Cards from customer rows. A personnummer that cannot be decrypted (no key configured, a damaged value) only drops that
  key: the card still matches on everything else."""
  unreadable = 0
  cards = []
  for row in rows:
    identities = [party_org_key(row["org_number"])]
    if row["personal_number"]:
      try:
        identities.append(party_org_key(reveal_stored_customer_personal_number(row["personal_number"])))
      except Exception:
        unreadable += 1
    cards.append(
      CustomerCard(
        id=str(row["id"]),
        identities=tuple(dict.fromkeys(key for key in identities if key)),
        vat=_vat_key(row["vat_number"]),
        number=_number_key(row["customer_number"]),
        name=customer_name_key(row["name"]),
      )
    )
  # Counted, never the value: the log must not carry a personnummer.
  if unreadable:
    log.warning("customer personal numbers left out of matching: not decryptable", count=unreadable)
  return cards


def _is_derived(source_id: str) -> bool:
  """An id the worker derives from an org number or an invoice, not from a source customer."""
  return source_id.startswith("invoice-party:")


type Within = Callable[[Awaitable[Any]], Awaitable[Any]]
"""Runs one read or write inside the caller's deadline, as a transaction of its own."""

_MAP_SCOPE: Final = "company_id = CAST(:c AS uuid) AND provider = :p AND account_key = :a AND resource = 'customers'"


async def adopt_existing_customers(session: AsyncSession, job: Mapping[str, Any], parties: Sequence[PartyCandidate], within: Within) -> int:
  """Map each unmapped source customer in `parties` onto the existing card it matches, before the batch is committed.
  Returns how many were mapped.

  Only cards the company had before the job started are candidates: folding one source customer into a card the job created
  for another (two departments under one org number) is the merge resolve_provider_migration_party refuses. Archived cards
  are left out. A name match never takes a card another source customer of the same connection already maps to; a derived id
  may."""
  # Without the job's start there is no telling the company's own cards from the job's.
  if not job.get("created_at"):
    return 0
  pending: dict[str, PartyFacts] = {}
  for party in parties:
    if party.source_id:
      pending.setdefault(party.source_id, party.facts)
  if not pending:
    return 0
  scope = {"c": job["company_id"], "p": job["provider"], "a": job["account_key"]}

  async def rows(sql: str, **params: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in (await within(session.execute(text(sql), params))).mappings()]

  mapped = await rows(f"SELECT source_id FROM migration_source_records WHERE {_MAP_SCOPE} AND source_id = ANY(:ids)", **scope, ids=list(pending))
  for row in mapped:
    pending.pop(row["source_id"], None)
  if not pending:
    return 0

  customers = await rows(
    """SELECT id, name, org_number, personal_number, vat_number, customer_number FROM customers
        WHERE company_id = CAST(:c AS uuid) AND archived_at IS NULL AND created_at < :since ORDER BY id""",
    c=job["company_id"],
    since=job["created_at"],
  )
  if not customers:
    return 0
  claims = await rows(f"SELECT source_id, target_id FROM migration_source_records WHERE {_MAP_SCOPE}", **scope)
  cards = build_customer_cards(customers)
  claimed = {str(claim["target_id"]) for claim in claims if not _is_derived(claim["source_id"])}

  adopted = 0
  for source_id, facts in pending.items():
    customer_id = match_existing_customer(facts, cards, frozenset() if _is_derived(source_id) else claimed)
    if customer_id is None:
      continue
    await within(adopt_provider_migration_invoice_party(session, job["id"], source_id, customer_id))
    if not _is_derived(source_id):
      claimed.add(customer_id)
    adopted += 1
  log.info("existing customers matched before commit", jobId=job["id"], unmapped=len(pending), adopted=adopted)
  return adopted
