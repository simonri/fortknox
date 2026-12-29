"""Brings the customer and supplier cards older imports wrote up to what the import writes today (crm#1436, one-off; port of
src/extensions/general/arcim-migration/lib/repair-imported-registers.ts). Driven by the register-repair cron.

The onboarding import saved every Fortnox customer and supplier its 90-second detail pass did not reach from Fortnox's short
list, which has no type, active flag, VAT number, country or terms; before 22 October it read no detail at all. Visma and
Bokio records were read under names those providers do not use. So a privatperson became a company with its personnummer in
plain text as org number, inactive records came along, and contact, address, VAT and bank fields stayed empty. The import is
fixed; this repairs what it already wrote.

Every card is read again from its provider (Fortnox's detail form, one request each) and gets what the import writes today,
never over a value someone set:

- filled: an empty column the record has (the re-sync gap fill rules).
- private: a company the provider calls a private person, with no personal_number and no org number or a personnummer as one:
  typed individual, the personnummer encrypted into personal_number, org_number cleared.
- foreign: a swedish_business with no country that the record makes an EU or non-EU business.
- terms: the 30-day import default where the record states other terms.
- currency: a supplier on SEK whose record bills in another currency.
- archived: a card the import made from a record the provider marks inactive, with no invoices.

Only a company whose connection still answers can be read; a consent that is gone leaves its cards as they are. A card is
found through the import's source map, else by identity the way the durable import matches (an inactive record only through
the source map). Every write is guarded on the values it was decided on, so a card someone changed since the read is left
alone, and each changed card is kept in register_repair_progress with what it held before.

Each read and write was a request of its own in Accounted. Here a company has a session of its own, each statement is
committed as it lands, and no transaction is held open while the provider is read."""

import asyncio
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal, NotRequired, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt, db_message
from api.common.execution_budget import ExecutionBudgetExceeded, with_execution_deadline
from api.common.invariants.org_number import party_org_key
from api.common.js_json import js_stringify
from api.common.logger import create_logger
from api.common.register_repair import append_register_repair_changed
from api.customers.personal_number_shape import looks_like_swedish_personal_number
from api.migration_providers.consent_resolution import ResolvedConsent, resolve_consent
from api.migration_providers.customer_match import (
  CustomerCard,
  PartyFacts,
  build_customer_cards,
  customer_name_key,
  customer_register_facts,
  match_existing_customer,
  party_number,
)
from api.migration_providers.customer_metadata import (
  build_customer_metadata_enrichment,
  build_supplier_enrichment,
  write_customer_enrichment,
  write_supplier_enrichment,
)
from api.migration_providers.entity_mapper import customer_identity_columns, map_customer, map_supplier
from api.migration_providers.provider_data_fetcher import fetch_migration_page, hydrate_customers, hydrate_suppliers
from api.migration_providers.repair_fortnox_supplier_numbers import consent_unusable, is_migration_reset_source, live_consent_ids
from api.vat.vat_number import normalize_vat_number
from api.worker import AsyncSessionMaker

log = create_logger("register-repair")

type Resource = Literal["customers", "suppliers"]
type RepairKind = Literal["filled", "private", "foreign", "terms", "currency", "archived"]
type Row = Mapping[str, Any]
type SourceMap = Mapping[str, Sequence[str]]

REPAIR_PROVIDERS: Final = ("fortnox", "visma", "bokio")
_RESOURCES: Final[tuple[Resource, ...]] = ("customers", "suppliers")

_IMPORT_DEFAULT_TERMS: Final = 30
_FOREIGN_TYPES: Final = frozenset({"eu_business", "non_eu_business"})
_IMPORT_DEFAULT_CURRENCY: Final = map_supplier({"party": {}}, "", "")["default_currency"]
"""What the import gives a supplier whose record names no currency: all the older import ever wrote."""
_MAX_PAGES: Final = 1000
_BATCH_SIZE: Final = 50
"""Detail reads per hydration call; a batch cut off by the deadline is read again by the next run."""


def _now_ms() -> float:
  return time.time() * 1000


class CompanyStatements:
  """One company's session, shared by its card writers: a statement at a time, each committed as it lands."""

  def __init__(self, session: AsyncSession) -> None:
    self.session = session
    self._lock = asyncio.Lock()

  async def run[T](self, statement: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async with self._lock:
      try:
        result = await statement(self.session)
        await self.session.commit()
      except Exception:
        await self.session.rollback()
        raise
    return result

  async def rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
    async def read(session: AsyncSession) -> list[dict[str, Any]]:
      return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]

    return await self.run(read)


# ── What one card gets ────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class CardRepair:
  resource: Resource
  id: str
  fill: dict[str, Any] | None = None
  """Empty columns to fill, written under the gap fill's own guards."""
  correct: dict[str, Any] = field(default_factory=dict)
  """Columns that still hold the old import's value, and their new value."""
  guard: dict[str, Any] = field(default_factory=dict)
  """The values `correct` is written only while they are still there."""
  was: dict[str, Any] = field(default_factory=dict)
  """What `correct` replaces, for the revert. A personnummer is never kept here."""
  kinds: list[RepairKind] = field(default_factory=list)
  key: str | None = None
  """The key of the record the card was decided from: where the next run starts when this one stops writing before it."""

  def replace(self, column: str, old: Any, new: Any, kind: RepairKind) -> None:
    self.correct[column] = new
    self.guard[column] = self.was[column] = old
    self.kinds.append(kind)

  def drop_archiving(self) -> None:
    for values in (self.correct, self.guard, self.was):
      values.pop("archived_at", None)
    self.kinds.remove("archived")


def _finished(repair: CardRepair, row: Row, mapped: Row, active: bool, source_mapped: bool, now: datetime) -> CardRepair | None:
  """The corrections both registers share, and the fill last."""
  if row["default_payment_terms"] == _IMPORT_DEFAULT_TERMS != mapped["default_payment_terms"]:
    repair.replace("default_payment_terms", _IMPORT_DEFAULT_TERMS, mapped["default_payment_terms"], "terms")
  if not active and source_mapped:
    repair.replace("archived_at", None, now, "archived")
  if repair.fill:
    repair.kinds.append("filled")
  return repair if repair.kinds else None


def customer_repair(row: Row, dto: Row, source_mapped: bool, now: datetime) -> CardRepair | None:
  """A customer card against the provider's record. `source_mapped`: the import made the card from this record."""
  # No provider, so no customer number: this repair fills none (crm#1744 left the numbers of earlier imports to a decision
  # of their own).
  mapped = map_customer(dto, "", "")
  repair = CardRepair("customers", str(row["id"]), build_customer_metadata_enrichment(row, mapped))
  org_number, customer_type = row["org_number"], row["customer_type"]
  if (
    dto.get("type") == "private"
    and customer_type != "individual"
    and not row["personal_number"]
    and (not org_number or looks_like_swedish_personal_number(org_number))
  ):
    # A sole trader's org number is a personnummer too: the provider's own type is what tells the two apart, never the
    # number. On a revert the org number is read back from personal_number.
    repair.replace("customer_type", customer_type, "individual", "private")
    repair.correct |= customer_identity_columns("individual", party_number(dto["party"]) if org_number is None else org_number)
    repair.guard |= {"org_number": org_number, "personal_number": None}
    if repair.fill:
      repair.fill.pop("org_number", None)
  elif customer_type == "swedish_business" and mapped["customer_type"] in _FOREIGN_TYPES and row["country"] is None:
    repair.replace("customer_type", customer_type, mapped["customer_type"], "foreign")
  return _finished(repair, row, mapped, dto["active"], source_mapped, now)


def supplier_repair(row: Row, dto: Row, source_mapped: bool, now: datetime) -> CardRepair | None:
  """The supplier twin of customer_repair."""
  # No chart read, so no default account: as customer_repair (crm#1744).
  mapped = map_supplier(dto, "", "")
  repair = CardRepair("suppliers", str(row["id"]), build_supplier_enrichment(row, mapped))
  if row["supplier_type"] == "swedish_business" and mapped["supplier_type"] in _FOREIGN_TYPES and row["country"] is None:
    repair.replace("supplier_type", "swedish_business", mapped["supplier_type"], "foreign")
  if row["default_currency"] == _IMPORT_DEFAULT_CURRENCY != mapped["default_currency"]:
    repair.replace("default_currency", _IMPORT_DEFAULT_CURRENCY, mapped["default_currency"], "currency")
  return _finished(repair, row, mapped, dto["active"], source_mapped, now)


# ── Finding the card behind each record ───────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SourceRecord:
  resource: Resource
  source_id: str
  active: bool
  facts: PartyFacts
  dto: Row

  @property
  def key(self) -> str:
    return _record_key(self.resource, self.source_id)


@dataclass(frozen=True)
class RecordMatch:
  record: SourceRecord
  card_id: str
  source_mapped: bool

  @property
  def key(self) -> str:
    """`<resource>:<source id>`; matches are read in this order."""
    return self.record.key


def _record_key(resource: str, source_id: str) -> str:
  return f"{resource}:{source_id}"


def _supplier_facts(dto: Row) -> PartyFacts:
  return PartyFacts(
    identity=party_org_key(party_number(dto["party"])),
    vat=normalize_vat_number(dto["vatNumber"]) or None if dto.get("vatNumber") else None,
    name=customer_name_key(dto["party"].get("name")),
  )


def source_record(provider: str, resource: Resource, dto: Row) -> SourceRecord | None:
  if not dto.get("id"):
    return None
  facts = customer_register_facts(provider, dto) if resource == "customers" else _supplier_facts(dto)
  return SourceRecord(resource, dto["id"], dto["active"], facts, dto)


def _candidate_index(cards: Iterable[CustomerCard]) -> Callable[[PartyFacts], list[CustomerCard]]:
  """The cards sharing a key with the facts, so a record is never compared with every card."""
  index: defaultdict[tuple[str, str | None], list[CustomerCard]] = defaultdict(list)
  for card in cards:
    keys = [*(("identity", identity) for identity in card.identities), ("vat", card.vat), ("number", card.number), ("name", card.name)]
    for key in keys:
      if key[1]:
        index[key].append(card)

  def candidates(facts: PartyFacts) -> list[CustomerCard]:
    keys = (("identity", facts.identity), ("vat", facts.vat), ("number", facts.number), ("name", facts.name))
    return list(dict.fromkeys(card for key in keys for card in index.get(key, ())))

  return candidates


def match_records(
  records: Iterable[SourceRecord], cards: Mapping[Resource, Sequence[CustomerCard]], source_map: SourceMap, start: str | None = None
) -> list[RecordMatch]:
  """The card each record names, in key order, from `start` on. Every record is matched, `start` or not, so a card claimed
  in an earlier run is claimed in this one too. A name match never takes a card another record maps to, and an inactive
  record the import never brought over is not looked for."""
  matches: list[RecordMatch] = []
  ordered = sorted(records, key=lambda record: record.key)
  for resource in _RESOURCES:
    known = {card.id for card in cards[resource]}
    candidates = _candidate_index(cards[resource])
    claimed = {target for key, targets in source_map.items() if key.startswith(f"{resource}:") for target in targets}
    for record in ordered:
      if record.resource != resource:
        continue
      targets = source_map.get(record.key)
      if targets:
        card_id = targets[0] if len(targets) == 1 else None
      elif not record.active:
        continue
      else:
        card_id = match_existing_customer(record.facts, candidates(record.facts), claimed)
        if card_id:
          claimed.add(card_id)
      if card_id in known and (start is None or record.key >= start):
        matches.append(RecordMatch(record, card_id, source_mapped=bool(targets)))
  return sorted(matches, key=lambda match: match.key)


# ── Reading ───────────────────────────────────────────────────────────────────────────────────────────────────────


class _ConsentRefusedError(Exception):
  """The provider refused the token partway through the detail reads; `cause` is its own error."""

  def __init__(self, cause: Exception | None) -> None:
    super().__init__(db_message(cause) if cause else "")
    self.cause = cause


class _OutOfTimeError(Exception):
  """The run's deadline passed before any record's detail was read: while listing the registers, or right after."""


def _fortnox_token_refused(provider: str, error: Exception) -> bool:
  """A Fortnox 401: the token aged out or the grant is gone, and one refresh tells which. Fortnox retires a token a moment
  before the expiry we stamp, so a company read across the hour meets a 401 on a live connection (B11)."""
  cause = error.cause if isinstance(error, _ConsentRefusedError) else error
  return provider == "fortnox" and getattr(cause, "status_code", None) == 401


async def _list_records(provider: str, connection: ResolvedConsent, deadline: float) -> list[SourceRecord]:
  records: list[SourceRecord] = []
  for resource in _RESOURCES:
    page: int | None = 1
    pages = 0
    while page is not None:
      # Checked before every page: a large register listed by a company that started late in the run went on long past the
      # cutoff, and the run was ended at its limit with every company's progress unsaved.
      if _now_ms() >= deadline:
        raise _OutOfTimeError
      if pages >= _MAX_PAGES:
        raise RuntimeError("PROVIDER_PAGE_LIMIT")
      pages += 1
      # The page itself runs inside the deadline too: the budget reaches the provider client, its rate limiter and its
      # retries, so a page in flight at the deadline is aborted instead of running up to three 60 s attempts on.
      try:
        result = await with_execution_deadline(
          deadline,
          "register-repair-list",
          lambda resource=resource, page=page: fetch_migration_page(provider, connection["accessToken"], connection.get("providerCompanyId"), resource, page),
        )
      except ExecutionBudgetExceeded as error:
        raise _OutOfTimeError from error
      records += [record for dto in result["items"] if (record := source_record(provider, resource, dto))]
      page = result["nextPage"]
  return records


_CARD_COLUMNS: Final[Mapping[Resource, str]] = {
  "customers": """id, name, customer_number, customer_type, org_number, personal_number, vat_number, contact_person,
                  invoice_email_cc_addresses, invoice_email_bcc_addresses, email, phone, address_line1, address_line2, postal_code,
                  city, country, notes, default_payment_terms""",
  "suppliers": """id, name, supplier_type, org_number, vat_number, email, phone, address_line1, address_line2, postal_code, city,
                  country, bankgiro, plusgiro, bank_account, clearing_number, account_number, iban, bic, notes,
                  default_payment_terms, default_currency""",
}


def _supplier_cards(rows: Iterable[Row]) -> list[CustomerCard]:
  return [
    CustomerCard(
      id=str(row["id"]),
      identities=(identity,) if (identity := party_org_key(row["org_number"])) else (),
      vat=normalize_vat_number(row["vat_number"]) or None if row["vat_number"] else None,
      name=customer_name_key(row["name"]),
    )
    for row in rows
  ]


async def _load_cards(db: CompanyStatements, company_id: str) -> dict[Resource, list[dict[str, Any]]]:
  return {
    resource: await db.rows(f"SELECT {columns} FROM {resource} WHERE company_id = CAST(:c AS uuid) AND archived_at IS NULL ORDER BY id", c=company_id)
    for resource, columns in _CARD_COLUMNS.items()
  }


async def _load_source_map(db: CompanyStatements, company_id: str, provider: str) -> dict[str, list[str]]:
  """Card ids by record key. A derived invoice-party id has no provider record behind it."""
  rows = await db.rows(
    """SELECT resource, source_id, target_id FROM migration_source_records
        WHERE company_id = CAST(:c AS uuid) AND provider = :p AND resource IN ('customers', 'suppliers') ORDER BY id""",
    c=company_id,
    p=provider,
  )
  found: defaultdict[str, dict[str, None]] = defaultdict(dict)
  for row in rows:
    if not row["source_id"].startswith("invoice-party:"):
      found[_record_key(row["resource"], row["source_id"])][str(row["target_id"])] = None
  return {key: list(targets) for key, targets in found.items()}


async def _read_records(provider: str, matches: Sequence[RecordMatch], connection: ResolvedConsent, deadline: float) -> tuple[dict[str, Row], str | None]:
  """Each match's record in the form today's import maps: Fortnox's detail form, read in batches until the deadline; Visma
  and Bokio list the whole record. The second value is the key of the first batch not read, or None when all were."""
  if provider != "fortnox":
    return {match.key: match.record.dto for match in matches}, None
  read: dict[str, Row] = {}
  for i in range(0, len(matches), _BATCH_SIZE):
    batch = matches[i : i + _BATCH_SIZE]
    if _now_ms() >= deadline:
      return read, batch[0].key
    for resource in _RESOURCES:
      # Fortnox can list a record twice, when rows shift between pages: it is read once.
      listed = list({match.record.source_id: dict(match.record.dto) for match in batch if match.record.resource == resource}.values())
      if not listed:
        continue
      hydrate = hydrate_customers if resource == "customers" else hydrate_suppliers
      result = await hydrate("fortnox", connection["accessToken"], connection.get("providerCompanyId"), listed, deadline - _now_ms())
      match result.hydration.get("abortedBy"):
        case "auth":
          raise _ConsentRefusedError(result.auth_error)
        case "budget":
          return read, batch[0].key
      # A record whose detail could not be read is left out: its list form is what went wrong.
      read |= {_record_key(resource, dto["id"]): dto for dto in result.parties if dto["id"] not in result.unhydrated_ids}
  return read, None


type ProviderReadState = Literal["fetched", "no_consent", "consent_expired", "failed", "out_of_time"]
"""out_of_time: the deadline passed before any record's detail was read (while listing, or right after it). Nothing was
decided and the company keeps its cursor."""


@dataclass(frozen=True)
class RegisterRepairPlan:
  state: ProviderReadState
  repairs: list[CardRepair] = field(default_factory=list)
  next: str | None = None
  error: str | None = None


async def _plan(
  db: CompanyStatements, company_id: str, provider: str, connection: ResolvedConsent, start: str | None, deadline: float, now: datetime
) -> RegisterRepairPlan:
  records = await _list_records(provider, connection, deadline)
  rows = await _load_cards(db, company_id)
  cards: dict[Resource, list[CustomerCard]] = {"customers": build_customer_cards(rows["customers"]), "suppliers": _supplier_cards(rows["suppliers"])}
  matches = match_records(records, cards, await _load_source_map(db, company_id, provider), start)
  read, following = await _read_records(provider, matches, connection, deadline)
  if not read and following is not None and _now_ms() >= deadline:
    raise _OutOfTimeError
  by_id = {resource: {str(row["id"]): row for row in rows[resource]} for resource in _RESOURCES}
  repairs: list[CardRepair] = []
  # Two records naming one card: the first decides, as the import's own match does.
  decided: set[tuple[Resource, str]] = set()
  for match in matches:
    resource, dto = match.record.resource, read.get(match.key)
    if dto is None or (resource, match.card_id) in decided:
      continue
    decided.add((resource, match.card_id))
    decide = customer_repair if resource == "customers" else supplier_repair
    repair = decide(by_id[resource][match.card_id], dto, match.source_mapped, now)
    if repair:
      repair.key = match.key
      repairs.append(repair)
  return RegisterRepairPlan("fetched", repairs, following)


async def plan_register_repair(
  db: CompanyStatements, company_id: str, provider: str, *, start: str | None, deadline: float, now: datetime | None = None
) -> RegisterRepairPlan:
  """What one run would write for a company's cards from one provider, without writing it."""
  now = now or datetime.now(UTC)
  consents = await db.run(lambda session: live_consent_ids(session, company_id, provider))
  if not consents:
    return RegisterRepairPlan("no_consent")

  async def connect(consent_id: str, rejected: str | None = None) -> ResolvedConsent:
    # May refresh the access token and store the rotated pair, exactly as a sync does.
    return await db.run(lambda session: resolve_consent(session, company_id, consent_id, rejected_access_token=rejected))

  last_error: str | None = None
  for consent_id in consents:
    connection: ResolvedConsent | None = None
    try:
      connection = await connect(consent_id)
      return await _plan(db, company_id, provider, connection, start, deadline, now)
    except Exception as error:
      failure = error
    # A 401 a fresh token cannot outlive is a refused connection.
    if connection is not None and _fortnox_token_refused(provider, failure):
      try:
        return await _plan(db, company_id, provider, await connect(consent_id, connection["accessToken"]), start, deadline, now)
      except Exception as error:
        failure = error
    if isinstance(failure, _OutOfTimeError):
      return RegisterRepairPlan("out_of_time", next=start)
    last_error = db_message(failure)
    if not isinstance(failure, _ConsentRefusedError) and not consent_unusable(failure):
      return RegisterRepairPlan("failed", error=last_error)
  return RegisterRepairPlan("consent_expired", error=last_error)


# ── Writing ───────────────────────────────────────────────────────────────────────────────────────────────────────


class ChangedCard(TypedDict):
  resource: Resource
  id: str
  kinds: list[RepairKind]
  filled: NotRequired[list[str]]
  was: NotRequired[dict[str, Any]]


@dataclass(frozen=True)
class AppliedRegisterRepairs:
  changed: list[ChangedCard]
  stopped_at: str | None
  """The key of the first card not written because the deadline passed, or None when every card was. Cards are written in key
  order, so everything before it is done and the next run starts there."""


def _written(resource: Resource, result: DbResult) -> bool:
  if result.error is not None:
    raise RuntimeError(f"{resource}: {db_message(result.error)}")
  return result.first is not None


async def _fill(db: CompanyStatements, company_id: str, repair: CardRepair, fill: Mapping[str, Any]) -> bool:
  write = write_customer_enrichment if repair.resource == "customers" else write_supplier_enrichment
  return _written(repair.resource, await db.run(lambda session: write(session, company_id, repair.id, fill)))


async def _correct(db: CompanyStatements, company_id: str, repair: CardRepair) -> bool:
  held = " AND ".join(f"{column} IS NULL" if value is None else f"{column} = :was_{column}" for column, value in repair.guard.items())
  statement = f"""UPDATE {repair.resource} SET {", ".join(f"{column} = :{column}" for column in repair.correct)}
                   WHERE id = CAST(:card_id AS uuid) AND company_id = CAST(:company_id AS uuid) AND {held} RETURNING id"""
  was = {f"was_{column}": value for column, value in repair.guard.items() if value is not None}
  params = {**repair.correct, **was, "card_id": repair.id, "company_id": company_id}
  return _written(repair.resource, await db.run(lambda session: attempt(session, statement, params)))


async def _keep_invoiced_cards(db: CompanyStatements, company_id: str, repairs: Sequence[CardRepair]) -> None:
  """A card with an invoice is never archived."""
  for resource, table, party in (("customers", "invoices", "customer_id"), ("suppliers", "supplier_invoices", "supplier_id")):
    archiving = [repair for repair in repairs if repair.resource == resource and "archived" in repair.kinds]
    if not archiving:
      continue
    found = await db.rows(
      f"SELECT DISTINCT {party} AS party FROM {table} WHERE company_id = CAST(:c AS uuid) AND {party} = ANY (CAST(:ids AS uuid[]))",
      c=company_id,
      ids=[repair.id for repair in archiving],
    )
    invoiced = {str(row["party"]) for row in found}
    for repair in archiving:
      if repair.id in invoiced:
        repair.drop_archiving()


async def apply_register_repairs(
  db: CompanyStatements,
  company_id: str,
  repairs: Sequence[CardRepair],
  *,
  concurrency: int = 10,
  deadline: float | None = None,
  on_changed: Callable[[ChangedCard], Awaitable[None]] | None = None,
) -> AppliedRegisterRepairs:
  """Writes the repairs, each part only while the card still holds what it was decided on. After `deadline` (epoch ms) no
  further card is started; the ones in flight finish. `on_changed` gets each changed card as soon as its writes are done, so
  the caller can keep the revert trail card by card: a run ended after its writes used to lose the whole list of what it had
  changed."""
  await _keep_invoiced_cards(db, company_id, repairs)
  changed: list[ChangedCard] = []
  following = 0
  failed = False

  async def write(repair: CardRepair) -> None:
    entry: ChangedCard = {"resource": repair.resource, "id": repair.id, "kinds": []}
    try:
      if repair.fill and await _fill(db, company_id, repair, repair.fill):
        entry["kinds"].append("filled")
        entry["filled"] = list(repair.fill)
      if repair.correct and await _correct(db, company_id, repair):
        entry["kinds"] += [kind for kind in repair.kinds if kind != "filled"]
        entry["was"] = repair.was
    finally:
      # A card whose fill landed before its correction failed is changed too: it goes on the trail with what it got.
      if entry["kinds"]:
        changed.append(entry)
        if on_changed:
          await on_changed(entry)

  async def work() -> None:
    nonlocal following, failed
    while not failed and following < len(repairs) and (deadline is None or _now_ms() < deadline):
      repair = repairs[following]
      following += 1
      try:
        await write(repair)
      except Exception:
        # The other writers take no new card, and finish the one in hand.
        failed = True
        raise

  # Settled, not raced: when one writer fails, the others still have a card in hand. Raising at the first failure let their
  # writes land, and be handed over, after the caller had already closed the trail, so those cards were changed with no
  # record of what they held.
  settled = await asyncio.gather(*(work() for _ in range(concurrency)), return_exceptions=True)
  for outcome in settled:
    if outcome is not None:
      raise outcome
  # Every writer has returned, so every card before `following` is written.
  return AppliedRegisterRepairs(changed, repairs[following].key if following < len(repairs) else None)


# ── The revert trail ──────────────────────────────────────────────────────────────────────────────────────────────

_TRAIL_FLUSH_CARDS: Final = 25
"""Changed cards per append."""
_TRAIL_FLUSH_MS: Final = 1_000
"""Once cards keep coming, none waits longer than this for its append."""


class RegisterRepairTrail:
  """The company's revert trail, appended as cards are changed. Written once, after the last card, it was lost with every run
  ended before that. One append per card would rewrite the growing array each time, so cards are appended in batches: at 25
  cards, after a second, and when the company's run ends (flush). A run that is ended loses the cards not yet appended.

  Cards an append did not take are kept in `unrecorded`, for the caller to write at the end of the company's run."""

  def __init__(self, db: CompanyStatements, company_id: str, provider: str, clock: Callable[[], float] = _now_ms) -> None:
    self._db = db
    self._company_id, self._provider, self._clock = company_id, provider, clock
    self._buffer: list[ChangedCard] = []
    self._last_flush = clock()
    self.unrecorded: list[ChangedCard] = []

  async def add(self, card: ChangedCard) -> None:
    self._buffer.append(card)
    if len(self._buffer) >= _TRAIL_FLUSH_CARDS or self._clock() - self._last_flush >= _TRAIL_FLUSH_MS:
      await self.flush()

  async def flush(self) -> None:
    if not self._buffer:
      return
    cards, self._buffer = self._buffer, []
    self._last_flush = self._clock()
    try:
      await self.append(cards)
    except Exception as error:
      log.warn(
        "register repair trail entries kept for the end of the run",
        {"companyId": self._company_id, "provider": self._provider, "error": db_message(error), "cards": len(cards)},
      )
      self.unrecorded += cards

  async def append(self, cards: list[ChangedCard]) -> None:
    await self._db.run(lambda session: append_register_repair_changed(session, self._company_id, self._provider, cards))


# ── The cron run ──────────────────────────────────────────────────────────────────────────────────────────────────

_MAX_ATTEMPTS: Final = 3
"""Runs in a row that fail, or read nothing new, before a company is given up on."""
_PARALLEL_COMPANIES: Final = 4
"""Companies read side by side; each provider limits each connection on its own."""
_MIN_COMPANY_MS: Final = 60_000
"""A company is not started with less time than this left in the run: listing a large Fortnox register takes most of a
minute."""
_WRITE_GRACE_MS: Final = 60_000
"""Cards decided just before the deadline are still written: the writes get this long after it, and stop where they are when
it is over. The cron's 150 s cutoff plus this leaves 90 s of its 300 for the writes in flight and each company's progress
row."""


@dataclass
class _Progress:
  """A company and provider's row in register_repair_progress, without the changed cards it keeps."""

  company_id: str
  provider: str
  next_key: str | None = None
  outcome: str | None = None
  attempts: int = 0
  counts: dict[str, int] = field(default_factory=dict)

  def missed(self, outcome: str) -> None:
    self.attempts += 1
    if self.attempts >= _MAX_ATTEMPTS:
      self.outcome = outcome


@dataclass
class _Summary:
  pending: int
  """Company and provider pairs with a live connection and no outcome yet, before this run."""
  worked: int = 0
  finished: int = 0
  changed: int = 0
  """Cards this run changed."""
  errors: int = 0
  """Companies whose run ended in an error that is not on their progress row (it could not be written)."""


async def _queue(session: AsyncSession) -> list[_Progress]:
  """Every company and provider with a live connection and no outcome yet, the most recently used connection first."""
  db = CompanyStatements(session)
  consents = await db.rows(
    """SELECT company_id, provider FROM provider_consents WHERE provider = ANY (:providers) AND status IN (0, 1)
        ORDER BY updated_at DESC, company_id""",
    providers=list(REPAIR_PROVIDERS),
  )
  progress = await db.rows("SELECT company_id, provider, next_key, outcome, attempts, counts FROM register_repair_progress")
  known = {(row["company_id"], row["provider"]): _Progress(**{**row, "company_id": str(row["company_id"])}) for row in progress}
  pairs = dict.fromkeys((consent["company_id"], consent["provider"]) for consent in consents)
  queue = [known.get(pair) or _Progress(str(pair[0]), pair[1]) for pair in pairs]
  return [row for row in queue if not row.outcome]


async def run_register_repair(session: AsyncSession, deadline: float) -> dict[str, Any]:
  """One cron run: works through every company and provider with a live connection and no outcome yet, each from its stored
  cursor, until the deadline. Idempotent: every write is guarded, so a run cut short repeats nothing harmful.

  `deadline` (epoch ms) ends the reading (listing and detail reads); card writes stop _WRITE_GRACE_MS after it, and each
  company then saves its cursor at the first card it did not write. One company's error never ends the run for the others.
  Answers `{pending, worked, finished, changed, errors}`."""
  queue = await _queue(session)
  summary = _Summary(pending=len(queue))

  async def work() -> None:
    while summary.worked < len(queue) and deadline - _now_ms() >= _MIN_COMPANY_MS:
      # The first companies get the whole run; the others start whenever one before them finishes, with whatever time is
      # left.
      had_whole_run = summary.worked < _PARALLEL_COMPANIES
      row = queue[summary.worked]
      summary.worked += 1
      try:
        async with AsyncSessionMaker() as own:
          changed = await _repair_company(CompanyStatements(own), row, deadline, had_whole_run)
      except Exception as error:
        # The company's progress row could not be written. Its card writes are guarded, so the next run repeats nothing.
        summary.errors += 1
        log.error(  # noqa: TRY400
          "register repair could not save a company's progress", error, {"companyId": row.company_id, "provider": row.provider}
        )
        continue
      summary.changed += changed
      if row.outcome:
        summary.finished += 1

  await asyncio.gather(*(work() for _ in range(_PARALLEL_COMPANIES)))
  return asdict(summary)


async def _work_company(
  db: CompanyStatements, row: _Progress, deadline: float, had_whole_run: bool, record: Callable[[ChangedCard], Awaitable[None]]
) -> str | None:
  """Reads and writes the company's cards and sets the row's outcome, cursor and attempts. Answers the plan's error."""
  company = await db.rows("SELECT archived_at FROM companies WHERE id = CAST(:c AS uuid)", c=row.company_id)
  if not company or company[0]["archived_at"] is not None:
    row.outcome = "archived"
    return None
  if await db.run(lambda session: is_migration_reset_source(session, row.company_id)):
    # Its cards are immutable (block_migration_reset_source_mutation).
    row.outcome = "migration_reset"
    return None

  plan = await plan_register_repair(db, row.company_id, row.provider, start=row.next_key, deadline=deadline)
  applied = await apply_register_repairs(db, row.company_id, plan.repairs, deadline=deadline + _WRITE_GRACE_MS, on_changed=record)
  # Where the next run starts: the first card left unwritten, else the first record left unread.
  following = applied.stopped_at or plan.next
  if plan.state in ("no_consent", "consent_expired"):
    row.outcome = plan.state
  elif plan.state == "failed":
    row.missed("failed")
  elif plan.state == "out_of_time":
    # A company that started late keeps its cursor and its attempts: the time ran out on the run, not on it. One that had the
    # whole run and still could not list its registers is counted, or it would be started first, and cut off, on every run.
    if had_whole_run:
      row.missed("stuck")
  elif following is None:
    row.outcome = "done"
  elif following == row.next_key:
    # The run read nothing past where it started: count it as a miss.
    row.missed("stuck")
  else:
    row.next_key = following
    row.attempts = 0
  return plan.error


async def _repair_company(db: CompanyStatements, row: _Progress, deadline: float, had_whole_run: bool) -> int:
  """One company's run, up to its saved progress. Answers how many cards it changed."""
  changed = 0
  # Each changed card goes onto the revert trail as it is written, in small batches.
  trail = RegisterRepairTrail(db, row.company_id, row.provider)

  async def record(card: ChangedCard) -> None:
    nonlocal changed
    changed += 1
    for kind in card["kinds"]:
      row.counts[kind] = row.counts.get(kind, 0) + 1
    await trail.add(card)

  try:
    last_error = await _work_company(db, row, deadline, had_whole_run, record)
  except Exception as error:
    last_error = db_message(error)
    row.missed("failed")
  # The cards still buffered, also after a write that failed part-way: every writer has settled by now, so every card changed
  # has been handed over.
  await trail.flush()
  await db.rows(
    """INSERT INTO register_repair_progress (company_id, provider, next_key, outcome, attempts, counts, last_error, updated_at)
       VALUES (CAST(:c AS uuid), :p, :next_key, :outcome, :attempts, CAST(:counts AS jsonb), :last_error, now())
       ON CONFLICT (company_id, provider) DO UPDATE SET
         next_key = excluded.next_key, outcome = excluded.outcome, attempts = excluded.attempts, counts = excluded.counts,
         last_error = excluded.last_error, updated_at = excluded.updated_at
       RETURNING company_id""",
    c=row.company_id,
    p=row.provider,
    next_key=row.next_key,
    outcome=row.outcome,
    attempts=row.attempts,
    counts=js_stringify(row.counts),
    last_error=last_error,
  )
  if row.outcome in ("failed", "stuck"):
    # Given up on for good: its cards stay as the old import wrote them. Once, here: the pair has an outcome now and is never
    # queued again.
    context = {"outcome": row.outcome, "attempts": row.attempts, "nextKey": row.next_key, "lastError": last_error}
    log.error("register repair gave up on a company", None, {"companyId": row.company_id, "provider": row.provider, **context})
  if trail.unrecorded:
    await trail.append(trail.unrecorded)
  return changed
