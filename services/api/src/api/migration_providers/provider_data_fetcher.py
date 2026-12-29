"""Registers read straight from a provider's API, as DTOs under their TS keys (port of
src/lib/providers/provider-data-fetcher.ts; fetchCompanyInfoDirect is company_information's).

An empty register means there is nothing to import, never that the provider answered nothing or that the token works: some
fetches answer without a request (Bokio and Björn Lundén need a company id the consent may lack, WINT has no supplier
register). A failed request raises.

Detail hydration. A list form can be short: Fortnox's and Briox's omit the net, the VAT and the rows, Björn Lundén's the
rows, and mapped as if complete they gave thousands of invoices 0 kr VAT. So a record that needs its detail form is read
from its own endpoint, inside a time budget: Fortnox allows 4 requests a second and the largest register holds 1 911
invoices. Drafts and open invoices go first, and what the budget did not reach is reported, never dropped."""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Final, Literal, cast

from api.common.execution_budget import ExecutionBudgetExceeded, current_execution_budget, with_execution_deadline
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_error import js_str
from api.common.logger import create_logger
from api.mailer.community_templates import encode_uri_component
from api.migration_providers.bjornlunden_client import BjornLundenClient, BjornLundenPage
from api.migration_providers.bjornlunden_config import BL_RESOURCE_CONFIGS, BjornLundenResourceConfig
from api.migration_providers.bokio_attachments import BokioVoucherEvidence, fetch_bokio_voucher_ref
from api.migration_providers.bokio_client import BokioClient, BokioPage
from api.migration_providers.bokio_config import BOKIO_RESOURCE_CONFIGS, BokioResourceConfig
from api.migration_providers.bokio_mapper import is_bokio_credit_note_payload
from api.migration_providers.bokio_supplier_evidence import enrich_bokio_supplier_invoice
from api.migration_providers.briox_client import BrioxClient, BrioxPage
from api.migration_providers.briox_config import BRIOX_RESOURCE_CONFIGS, BrioxResourceConfig
from api.migration_providers.fortnox_client import FortnoxClient, FortnoxPage
from api.migration_providers.fortnox_config import FORTNOX_RESOURCE_CONFIGS, FortnoxResourceConfig
from api.migration_providers.fortnox_mapper import fortnox_supplier_invoice_not_open
from api.migration_providers.provider_dto import Dto, ResourceConfig, ResourceType
from api.migration_providers.provider_errors import BokioApiError, is_provider_refusal
from api.migration_providers.visma_client import VismaClient, VismaPage
from api.migration_providers.visma_config import VISMA_RESOURCE_CONFIGS, VismaResourceConfig
from api.migration_providers.wint_client import WintClient
from api.migration_providers.wint_config import WINT_RESOURCE_CONFIGS, WintResourceConfig

log = create_logger("providers/provider-data-fetcher")

# One of each, holding its rate limiter.
_fortnox_client: Final = FortnoxClient()
_visma_client: Final = VismaClient()
_briox_client: Final = BrioxClient()
_bokio_client: Final = BokioClient()
_bjorn_lunden_client: Final = BjornLundenClient()
_wint_client: Final = WintClient()

MIGRATION_LIST_TIMEOUT_MS: Final = 60_000
"""Per attempt, for a register page: a 1000-row page is a report, and the clients' 15 s are sized for one record. The
migration worker's execution budget still ends the request, its rate-limit wait and its retries at the deadline."""

_FORTNOX_PAGE_SIZE: Final = 500
_VISMA_PAGE_SIZE: Final = 1000
_BOKIO_PAGE_SIZE: Final = 100
"""The most /credit-notes accepts."""

type _Configs = Mapping[ResourceType, ResourceConfig]

_CONFIGS: Final[Mapping[str, _Configs]] = {
  "fortnox": FORTNOX_RESOURCE_CONFIGS,
  "visma": VISMA_RESOURCE_CONFIGS,
  "briox": BRIOX_RESOURCE_CONFIGS,
  "bokio": BOKIO_RESOURCE_CONFIGS,
  "bjornlunden": BL_RESOURCE_CONFIGS,
  "wint": WINT_RESOURCE_CONFIGS,
}
_COMPANY_KEYED: Final = ("bokio", "bjornlunden")
"""Their requests name the company."""

_MIGRATION_RESOURCES: Final = {
  "customers": ResourceType.CUSTOMERS,
  "suppliers": ResourceType.SUPPLIERS,
  "salesInvoices": ResourceType.SALES_INVOICES,
  "supplierInvoices": ResourceType.SUPPLIER_INVOICES,
}


def _config_of(provider: str, resource: ResourceType) -> ResourceConfig | None:
  return _CONFIGS.get(provider, {}).get(resource)


def _reachable(provider: str, resource: ResourceType, company_id: str | None) -> ResourceConfig | None:
  """The config of a resource this connection can ask for, or None."""
  return None if provider in _COMPANY_KEYED and not company_id else _config_of(provider, resource)


# ── One page ─────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _WintRegisterPage:
  items: list[dict[str, Any]]
  page: int
  total_pages: int
  total_count: int


type _RegisterPage = FortnoxPage | VismaPage | BrioxPage | BokioPage | BjornLundenPage | _WintRegisterPage


async def _register_page(config: ResourceConfig, access_token: str, company_id: str, page: int) -> _RegisterPage:
  path, timeout_ms = config.list_endpoint, MIGRATION_LIST_TIMEOUT_MS
  match config:
    case FortnoxResourceConfig():
      return await _fortnox_client.get_page(access_token, path, config.list_key, page=page, timeout_ms=timeout_ms)
    case VismaResourceConfig():
      return await _visma_client.get_page(access_token, path, page=page, page_size=_VISMA_PAGE_SIZE, timeout_ms=timeout_ms)
    case BrioxResourceConfig():
      return await _briox_client.get_page(access_token, path, config.list_key, page=page, timeout_ms=timeout_ms)
    case BokioResourceConfig():
      return await _bokio_client.get_page(access_token, company_id, path, page=page, timeout_ms=timeout_ms)
    case BjornLundenResourceConfig():
      return await _bjorn_lunden_client.get_page(access_token, company_id, path, page=page, timeout_ms=timeout_ms)
    case WintResourceConfig():
      served = await _wint_client.get_page(access_token, path, page=page, timeout_ms=timeout_ms)
      total_pages = math.ceil(served.total_items / served.page_size) if served.page_size else 0
      return _WintRegisterPage(served.items, served.page, total_pages, served.total_items)
    case _:
      raise TypeError(f"No client for {type(config).__name__}")


def _keep_open_fortnox_supplier_invoices(items: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
  """The open payables of a Fortnox supplier invoice list, and how many were left out by reason."""
  kept: list[dict[str, Any]] = []
  declined: dict[str, int] = {}
  for item in items:
    reason = fortnox_supplier_invoice_not_open(item)
    if reason:
      declined[reason] = declined.get(reason, 0) + 1
    else:
      kept.append(item)
  return kept, declined


async def fetch_migration_page(
  provider: str, access_token: str, provider_company_id: str | None, resource: str, page: int, *, all_supplier_invoices: bool = False
) -> dict[str, Any]:
  """One page of a register as DTOs, never the whole register: `{items, nextPage, total, declined?}`, nextPage None on the
  last. A Fortnox supplier invoice page keeps only the open invoices, and says under `declined` how many it left out,
  unless `all_supplier_invoices`; every other provider lists the whole register regardless."""
  kind = _MIGRATION_RESOURCES[resource]
  nothing: dict[str, Any] = {"items": [], "nextPage": None, "total": 0}
  config = _config_of(provider, kind)
  if config is None:
    return nothing
  if provider in _COMPANY_KEYED and not provider_company_id:
    raise RuntimeError("MIGRATION_SOURCE_IDENTITY_MISSING")
  company_id = provider_company_id or ""
  try:
    result = await _register_page(config, access_token, company_id, page)
  except BokioApiError as error:
    # Bokio's supplier endpoints are optional.
    if error.status_code == 404 and resource in ("suppliers", "supplierInvoices"):
      return nothing
    raise
  if result.page != page:
    raise RuntimeError("MIGRATION_PROVIDER_PAGE_MISMATCH")
  if not result.items and page < result.total_pages:
    raise RuntimeError("MIGRATION_PROVIDER_EMPTY_PAGE")

  answer: dict[str, Any] = {"nextPage": page + 1 if page < result.total_pages else None, "total": result.total_count}
  items = result.items
  if provider == "fortnox" and resource == "supplierInvoices" and not all_supplier_invoices:
    # After the checks above: a page of only paid invoices is no end of the register.
    items, answer["declined"] = _keep_open_fortnox_supplier_invoices(items)
  if provider == "bokio" and resource == "salesInvoices" and page == 1:
    # The worker keeps one cursor per resource, so Bokio's second sales endpoint cannot have pages of its own: its whole
    # register rides on page 1.
    credit_notes = await _bokio_credit_notes(access_token, company_id, MIGRATION_LIST_TIMEOUT_MS)
    items = _merge_bokio_sales_documents(credit_notes, items)
    answer["total"] += len(credit_notes)
  return {"items": [config.mapper(item) for item in items], **answer}


# ── Invoice completion ───────────────────────────────────────────────────────────────────────────────────────────


def _issue_day(value: Any) -> str | None:
  """The calendar date a document states, None when it names no real one."""
  day = value[:10] if isinstance(value, str) else None
  if day is None or not is_iso_date_shaped(day):
    return None
  try:
    date.fromisoformat(day)
  except ValueError:
    return None
  return day


async def _bokio_completion_page(access_token: str, company_id: str | None, part: str, page: int) -> tuple[list[Dto], int | None]:
  if not company_id:
    raise RuntimeError("MIGRATION_SOURCE_IDENTITY_MISSING")
  config = BOKIO_RESOURCE_CONFIGS[ResourceType.CREDIT_NOTES if part == "creditNotes" else ResourceType.SALES_INVOICES]
  try:
    result = await _bokio_client.get_page(
      access_token, company_id, config.list_endpoint, page=page, page_size=_BOKIO_PAGE_SIZE, timeout_ms=MIGRATION_LIST_TIMEOUT_MS
    )
  except BokioApiError as error:
    if part == "creditNotes" and error.status_code == 404:
      return [], None
    raise
  if result.page != page or (not result.items and page < result.total_pages):
    raise RuntimeError("MIGRATION_PROVIDER_PAGE_MISMATCH")
  mapper = BOKIO_RESOURCE_CONFIGS[ResourceType.SALES_INVOICES].mapper
  return [mapper(item) for item in result.items], page + 1 if page < result.total_pages else None


async def fetch_invoice_completion_page(provider: str, access_token: str, provider_company_id: str | None, part: str, page: int) -> dict[str, Any]:
  """One page of the provider's customer invoices as the discovery evidence of the invoice-row pass, no customer, line or
  amount: `{sources: [{id, detailId, invoiceNumber, issueDate, creditNote}], nextPage, nextPart}`. A document without an
  id, a number or a real date is no evidence and is left out."""
  next_page: int | None
  next_part = part
  if provider == "bokio":
    invoices, next_page = await _bokio_completion_page(access_token, provider_company_id, part, page)
    if next_page is None and part == "invoices":
      next_page, next_part = 1, "creditNotes"
  else:
    listed = await fetch_migration_page(provider, access_token, provider_company_id, "salesInvoices", page)
    invoices, next_page = listed["items"], listed["nextPage"]
  id_field = _CONFIGS[provider][ResourceType.SALES_INVOICES].id_field
  return {
    "sources": [
      {
        "id": dto["id"],
        "detailId": _detail_id(dto, id_field),
        "invoiceNumber": dto["invoiceNumber"],
        "issueDate": day,
        "creditNote": provider == "bokio" and (part == "creditNotes" or is_bokio_credit_note_payload(dto.get("_raw"))),
      }
      for dto in invoices
      if dto.get("id") and dto.get("invoiceNumber") and (day := _issue_day(dto.get("issueDate")))
    ],
    "nextPage": next_page,
    "nextPart": next_part,
  }


async def fetch_invoice_completion_detail(
  provider: str, access_token: str, provider_company_id: str | None, source: Mapping[str, Any]
) -> dict[str, Any] | None:
  """The SalesInvoiceDto a stored source reference names, through the migration's own adapter and mapper."""
  detail = _detail_source(provider, ResourceType.SALES_INVOICES, access_token, provider_company_id)
  if detail is None:
    raise RuntimeError("INVOICE_COMPLETION_DETAIL_UNSUPPORTED")
  raw = await detail.fetch({"id": source["id"], "_raw": {"_completionDetailId": source["detailId"], "_completionCreditNote": source["creditNote"]}})
  return None if raw is None else detail.mapper(raw)


# ── Whole registers ──────────────────────────────────────────────────────────────────────────────────────────────


async def _all_pages(fetch: Callable[[int], Awaitable[BokioPage | BjornLundenPage]]) -> list[dict[str, Any]]:
  items: list[dict[str, Any]] = []
  page = 1
  while True:
    result = await fetch(page)
    items += result.items
    page += 1
    if page > result.total_pages:
      return items


async def _register(config: ResourceConfig, access_token: str, company_id: str | None, *, page_size: int | None = None) -> list[dict[str, Any]]:
  """Every row of a register, raw. `page_size` is Fortnox's."""
  path, company = config.list_endpoint, company_id or ""
  match config:
    case FortnoxResourceConfig():
      return await _fortnox_client.get_paginated(access_token, path, config.list_key, page_size=page_size)
    case VismaResourceConfig():
      return await _visma_client.get_paginated(access_token, path)
    case BrioxResourceConfig():
      return await _briox_client.get_paginated(access_token, path, config.list_key)
    case BokioResourceConfig():
      return await _all_pages(lambda page: _bokio_client.get_page(access_token, company, path, page=page))
    case BjornLundenResourceConfig():
      return await _all_pages(lambda page: _bjorn_lunden_client.get_page(access_token, company, path, page=page))
    case WintResourceConfig():
      return await _wint_client.get_paginated(access_token, path)
    case _:
      raise TypeError(f"No client for {type(config).__name__}")


async def _bokio_credit_notes(access_token: str, company_id: str, timeout_ms: float | None = None) -> list[dict[str, Any]]:
  """Every Bokio kreditfaktura, raw: a resource beside /invoices with a scope of its own, which a register read from
  /invoices alone misses. A 404 means the account has no such resource; a 401 or 403 raises, because a run that silently
  drops every credit note is what this read exists to prevent."""
  path = BOKIO_RESOURCE_CONFIGS[ResourceType.CREDIT_NOTES].list_endpoint
  try:
    return await _all_pages(lambda page: _bokio_client.get_page(access_token, company_id, path, page=page, page_size=_BOKIO_PAGE_SIZE, timeout_ms=timeout_ms))
  except BokioApiError as error:
    if error.status_code != 404:
      raise
    log.info("Bokio credit-notes endpoint not available (404), skipping")
    return []


def _merge_bokio_sales_documents(credit_notes: list[dict[str, Any]], invoices: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """One sales register out of Bokio's two endpoints. /invoices can repeat a credit note under its own id, but only the
  /credit-notes form names the credited invoice, so that form wins and comes first: the importer keeps the first record
  per id."""

  def document_id(raw: dict[str, Any]) -> str:
    value = raw.get("id")
    return "" if value is None else js_str(value)

  credited = {document_id(raw) for raw in credit_notes} - {""}
  return [*credit_notes, *(raw for raw in invoices if document_id(raw) not in credited)]


async def fetch_accounting_accounts_direct(provider: str, access_token: str) -> list[dict[str, Any]]:
  """The provider's chart as `{accountNumber, name, vatCode?, active}`, with the VAT code per account that SIE leaves out.
  Fortnox only, whose codes are documented; the others' are unverified, so they answer nothing. Without a financial year
  Fortnox lists the current year's chart, the one its user sees."""
  if provider != "fortnox":
    return []
  config = FORTNOX_RESOURCE_CONFIGS[ResourceType.ACCOUNTING_ACCOUNTS]
  return [config.mapper(item) for item in await _register(config, access_token, None, page_size=_FORTNOX_PAGE_SIZE)]


async def fetch_sales_invoices_direct(provider: str, access_token: str, provider_company_id: str | None = None) -> list[dict[str, Any]]:
  """The provider's customer invoice register as SalesInvoiceDtos, Bokio's credit notes among them."""
  config = _reachable(provider, ResourceType.SALES_INVOICES, provider_company_id)
  if config is None:
    return []
  items = await _register(config, access_token, provider_company_id)
  if provider == "bokio" and provider_company_id:
    credit_notes = await _bokio_credit_notes(access_token, provider_company_id)
    log.info(f"Bokio invoices: {len(items)} invoices, {len(credit_notes)} credit notes")
    items = _merge_bokio_sales_documents(credit_notes, items)
  return [config.mapper(item) for item in items]


async def fetch_supplier_invoices_direct(provider: str, access_token: str, provider_company_id: str | None = None) -> list[dict[str, Any]]:
  """The provider's supplier invoice register as SupplierInvoiceDtos: Fortnox's open ones, as the migration job reads it."""
  config = _reachable(provider, ResourceType.SUPPLIER_INVOICES, provider_company_id)
  if config is None:
    return []
  try:
    items = await _register(config, access_token, provider_company_id, page_size=_FORTNOX_PAGE_SIZE)
  except BokioApiError as error:
    if error.status_code != 404:
      raise
    log.info("Bokio supplier-invoices endpoint not available (404), skipping")
    return []
  if provider == "fortnox":
    items, _ = _keep_open_fortnox_supplier_invoices(items)
  return [config.mapper(item) for item in items]


# ── Detail hydration ─────────────────────────────────────────────────────────────────────────────────────────────

DEFAULT_HYDRATION_BUDGET_MS: Final = 90_000
"""Hydration is one step among many of a run; this covers every open invoice of the largest registers at Fortnox's rate."""

_HYDRATION_CONCURRENCY: Final = 3
"""The provider's rate limiter is the real limit."""


@dataclass(frozen=True, slots=True)
class HydratedInvoices:
  invoices: list[dict[str, Any]]
  unhydrated_ids: frozenset[str] = frozenset()
  """The invoices that needed a detail form and did not get one: a field only that form carries is unknown for them, not
  absent."""
  hydration: dict[str, Any] = field(default_factory=dict)
  """What the pass managed: `{needed, hydrated, failed, skippedForBudget, abortedBy?}`. abortedBy is "auth" when the
  provider refused the token or the scope, "budget" when the time ran out."""
  auth_error: Exception | None = None
  """The provider's own error behind abortedBy "auth", which tells a dead token (401) from a resource it may not read
  (403). Not in the report, which is stored."""
  excluded: list[dict[str, Any]] | None = None
  """The listed invoices `select` declined before the detail pass."""


@dataclass(frozen=True)
class HydratedParties:
  """hydrateCustomers / hydrateSuppliers: the register records in their detail form."""

  parties: list[dict[str, Any]]
  unhydrated_ids: frozenset[str] = frozenset()
  """The records that needed a detail form and did not get one."""
  hydration: dict[str, Any] = field(default_factory=dict)
  auth_error: Exception | None = None


type InvoiceSelect = Callable[[dict[str, Any]], bool]
"""Which listed invoices are worth a detail request; it reads the list form."""


def _detail_id(dto: Mapping[str, Any], id_field: str) -> str:
  """The id the detail endpoint expects, which the config names and the DTO's id need not be: Björn Lundén's sales
  invoices are addressed by `invoiceNumber` while their DTO's id is the entityId."""
  raw = dto.get("_raw") or {}
  value = raw.get("_completionDetailId")
  if value is None:
    value = raw.get(id_field)
  return dto["id"] if value is None or value == "" else js_str(value)


@dataclass(frozen=True, slots=True)
class _DetailSource:
  fetch: Callable[[Mapping[str, Any]], Awaitable[dict[str, Any] | None]]
  """The raw detail payload of a listed record, None when the answer holds none."""
  mapper: Callable[[Mapping[str, Any]], Dto]


def _detail_source(provider: str, resource: ResourceType, access_token: str, company_id: str | None) -> _DetailSource | None:
  """Where the detail forms of a register come from, or None when this connection cannot be asked for them."""
  config = _reachable(provider, resource, company_id)
  if config is None:
    return None
  company = company_id or ""

  def path(dto: Mapping[str, Any], at: ResourceConfig = config) -> str:
    return at.detail_endpoint.replace("{id}", encode_uri_component(_detail_id(dto, at.id_field)))

  async def fetch(dto: Mapping[str, Any]) -> dict[str, Any] | None:
    match config:
      case FortnoxResourceConfig():
        return (await _fortnox_client.get(access_token, path(dto))).get(config.detail_key)
      case VismaResourceConfig():
        return await _visma_client.get(access_token, path(dto))
      case BrioxResourceConfig():
        response = await _briox_client.get(access_token, path(dto))
        return response.get(config.detail_key) if config.detail_key else response
      case BokioResourceConfig():
        # /invoices/{id} answers 404 for a credit note.
        raw = dto.get("_raw") or {}
        credit_note = resource == ResourceType.SALES_INVOICES and (raw.get("_completionCreditNote") or is_bokio_credit_note_payload(raw))
        target = path(dto, BOKIO_RESOURCE_CONFIGS[ResourceType.CREDIT_NOTES]) if credit_note else path(dto)
        return await _bokio_client.get_detail(access_token, company, target)
      case BjornLundenResourceConfig():
        return await _bjorn_lunden_client.get_detail(access_token, company, path(dto))
      case _:
        return await _wint_client.get(access_token, path(dto))

  return _DetailSource(fetch, config.mapper)


def _invoice_needs_detail(dto: Mapping[str, Any]) -> bool:
  """A list form with its VAT, its net and its rows describes the invoice; a request would learn nothing."""
  return dto.get("taxTotal") is None or dto["legalMonetaryTotal"].get("lineExtensionAmount") is None or not dto["lines"]


def _invoice_rank(dto: Mapping[str, Any]) -> int:
  """Drafts first, the next documents the user sends and unsendable without rows; then the unpaid, which a payment match or
  a credit note will book; then the paid."""
  return 0 if dto.get("status") == "draft" else 2 if dto["paymentStatus"]["paid"] else 1


@dataclass(frozen=True, slots=True)
class _Enrichment:
  needed: Callable[[Dto], bool]
  apply: Callable[[Dto], Awaitable[Dto]]


def _bokio_voucher_enrichment(provider: str, access_token: str, company_id: str | None, *, supplier: bool = False) -> _Enrichment | None:
  """Bokio names an invoice's journal entry by UUID, and the SIE linker needs its voucher number: read that one entry, once
  for all the invoices that name it. The entries live as long as the pass, so none leaks to another company."""
  if provider != "bokio" or not company_id:
    return None
  entries: dict[str, asyncio.Future[BokioVoucherEvidence]] = {}

  def entry_id(dto: Dto) -> str | None:
    ref = (dto.get("_raw") or {}).get("journalEntryRef")
    value = ref.get("id") if isinstance(ref, dict) else None
    return value if isinstance(value, str) and value else None

  def needed(dto: Dto) -> bool:
    known = (dto.get("supplierEvidence") or {}).get("sourceEntryId") if supplier else dto.get("sourceVoucher")
    return not known and entry_id(dto) is not None

  async def apply(dto: Dto) -> Dto:
    key = cast(str, entry_id(dto))
    if key not in entries:
      entries[key] = asyncio.ensure_future(fetch_bokio_voucher_ref(_bokio_client, access_token, company_id, key))
    entry = await entries[key]
    if supplier:
      return enrich_bokio_supplier_invoice(dto, entry)
    return {**dto, "sourceVoucher": {"series": entry.ref.series, "number": entry.ref.number}}

  return _Enrichment(needed, apply)


@dataclass(slots=True)
class _Pass:
  """One hydration pass: the records in the order given, each in the latest form that could be read."""

  items: list[Dto]
  unhydrated: set[str] = field(default_factory=set)
  needed: int = 0
  hydrated: int = 0
  failed: int = 0
  skipped: int = 0
  aborted_by: Literal["auth", "budget"] | None = None
  auth_error: Exception | None = None

  def report(self) -> dict[str, Any]:
    counts = {"needed": self.needed, "hydrated": self.hydrated, "failed": self.failed, "skippedForBudget": self.skipped}
    return counts if self.aborted_by is None else {**counts, "abortedBy": self.aborted_by}


async def _hydrate_register(
  items: Sequence[Dto],
  needs_detail: Callable[[Dto], bool],
  detail: _DetailSource | None,
  label: str,
  budget_ms: float,
  *,
  enrichment: _Enrichment | None = None,
  rank: Callable[[Dto], int] = lambda _dto: 0,
) -> _Pass:
  """Replace list-form records with their detail form, by `rank` and within it in list order. A record that could not be read
  keeps the form it has; none is lost."""
  done = _Pass(list(items))
  if detail is None:
    return done

  def enrichable(dto: Dto) -> bool:
    return enrichment is not None and enrichment.needed(dto)

  pending = [(index, dto) for index, dto in enumerate(items) if dto["id"] and (needs_detail(dto) or enrichable(dto))]
  if not pending:
    return done
  pending.sort(key=lambda entry: rank(entry[1]))
  done.needed = len(pending)
  done.unhydrated = {dto["id"] for _, dto in pending}
  budget = current_execution_budget()
  deadline = min(time.time() * 1000 + budget_ms, budget.deadline if budget else math.inf)

  async def hydrate(index: int, dto: Dto) -> None:
    if needs_detail(dto):
      raw = await with_execution_deadline(deadline, "invoice-detail", lambda: detail.fetch(dto))
      if raw is None:
        done.failed += 1
        return
      # Kept even if the voucher lookup below fails.
      done.items[index] = detail.mapper(raw)
    result = done.items[index]
    if enrichment is not None and enrichment.needed(result):
      done.items[index] = await with_execution_deadline(deadline, "invoice-enrichment", lambda: enrichment.apply(result))
    done.hydrated += 1
    done.unhydrated.discard(dto["id"])

  queue = iter(pending)

  async def work() -> None:
    for index, dto in queue:
      if done.aborted_by is None and time.time() * 1000 >= deadline:
        done.aborted_by = "budget"
      if done.aborted_by is not None:
        done.skipped += 1
        continue
      try:
        await hydrate(index, dto)
      except ExecutionBudgetExceeded:
        done.skipped += 1
        done.aborted_by = "budget"
      except Exception as error:
        done.failed += 1
        if is_provider_refusal(error):
          # Every remaining request would be refused alike, and spend the rate limit all companies share.
          done.aborted_by, done.auth_error = "auth", error
          log.warn(f"{label} hydration stopped: provider rejected the token or scope", {"reason": str(error)})
        else:
          log.warn(f"{label} detail fetch failed for {dto['id']}", {"reason": str(error)})

  await asyncio.gather(*(work() for _ in range(min(_HYDRATION_CONCURRENCY, len(pending)))))
  log.info(
    f"{label} hydration: {done.hydrated}/{done.needed} hydrated, {done.failed} failed, {done.skipped} not attempted"
    + (f" (stopped early: {done.aborted_by})" if done.aborted_by else "")
  )
  return done


async def hydrate_sales_invoices(
  provider: str,
  access_token: str,
  provider_company_id: str | None,
  invoices: Sequence[dict[str, Any]],
  budget_ms: float = DEFAULT_HYDRATION_BUDGET_MS,
) -> HydratedInvoices:
  """Already listed sales invoices with their detail form, inside `budget_ms`, in the order given. A follow-up hands in the
  invoices it still lacks rows for: hydrating the whole register again would spend every run on the same ones."""
  done = await _hydrate_register(
    invoices,
    _invoice_needs_detail,
    _detail_source(provider, ResourceType.SALES_INVOICES, access_token, provider_company_id),
    f"{provider} sales-invoice",
    budget_ms,
    enrichment=_bokio_voucher_enrichment(provider, access_token, provider_company_id),
    rank=_invoice_rank,
  )
  return HydratedInvoices(done.items, frozenset(done.unhydrated), done.report(), done.auth_error)


async def hydrate_supplier_invoices(
  provider: str,
  access_token: str,
  provider_company_id: str | None,
  invoices: Sequence[dict[str, Any]],
  budget_ms: float = DEFAULT_HYDRATION_BUDGET_MS,
) -> HydratedInvoices:
  """Already listed supplier invoices with their detail form, inside `budget_ms`. Bokio's list form is the whole invoice:
  its invoices get the evidence of their voucher instead, or of their own rows when it could not be read."""
  done = await _hydrate_register(
    invoices,
    (lambda _dto: False) if provider == "bokio" else _invoice_needs_detail,
    _detail_source(provider, ResourceType.SUPPLIER_INVOICES, access_token, provider_company_id),
    f"{provider} supplier-invoice",
    budget_ms,
    enrichment=_bokio_voucher_enrichment(provider, access_token, provider_company_id, supplier=True),
    rank=_invoice_rank,
  )
  items = [dto if dto.get("supplierEvidence") else enrich_bokio_supplier_invoice(dto) for dto in done.items] if provider == "bokio" else done.items
  return HydratedInvoices(items, frozenset(done.unhydrated), done.report(), done.auth_error)


type _HydrateInvoices = Callable[[str, str, str | None, Sequence[dict[str, Any]], float], Awaitable[HydratedInvoices]]


async def _hydrate_selected(
  hydrate: _HydrateInvoices,
  listed: list[dict[str, Any]],
  source: tuple[str, str, str | None],
  budget_ms: float,
  select: InvoiceSelect | None,
) -> HydratedInvoices:
  kept = [dto for dto in listed if select is None or select(dto)]
  excluded = [] if select is None else [dto for dto in listed if not select(dto)]
  done = await hydrate(*source, kept, budget_ms)
  return HydratedInvoices(done.invoices, done.unhydrated_ids, done.hydration, done.auth_error, excluded)


async def fetch_sales_invoices_hydrated(
  provider: str,
  access_token: str,
  provider_company_id: str | None = None,
  budget_ms: float = DEFAULT_HYDRATION_BUDGET_MS,
  select: InvoiceSelect | None = None,
) -> HydratedInvoices:
  """The provider's sales invoice register, each invoice with its detail form as far as the budget reaches."""
  source = (provider, access_token, provider_company_id)
  return await _hydrate_selected(hydrate_sales_invoices, await fetch_sales_invoices_direct(*source), source, budget_ms, select)


async def fetch_supplier_invoices_hydrated(
  provider: str,
  access_token: str,
  provider_company_id: str | None = None,
  budget_ms: float = DEFAULT_HYDRATION_BUDGET_MS,
  select: InvoiceSelect | None = None,
) -> HydratedInvoices:
  """The supplier twin of fetch_sales_invoices_hydrated."""
  source = (provider, access_token, provider_company_id)
  return await _hydrate_selected(hydrate_supplier_invoices, await fetch_supplier_invoices_direct(*source), source, budget_ms, select)


async def _hydrate_parties(
  resource: ResourceType, provider: str, access_token: str, company_id: str | None, listed: Sequence[dict[str, Any]], budget_ms: float
) -> HydratedParties:
  """Fortnox lists its customers and suppliers in a short form that leaves out payment terms, VAT number, invoice e-mail and
  country without a word, so each is read from its own record. The other providers' lists are the whole record."""
  done = await _hydrate_register(
    listed,
    lambda _dto: provider == "fortnox",
    _detail_source(provider, resource, access_token, company_id),
    f"{provider} {resource.removesuffix('s')}",
    budget_ms,
  )
  return HydratedParties(done.items, frozenset(done.unhydrated), done.report(), done.auth_error)


async def hydrate_customers(
  provider: str,
  access_token: str,
  provider_company_id: str | None,
  customers: Sequence[dict[str, Any]],
  budget_ms: float = DEFAULT_HYDRATION_BUDGET_MS,
) -> HydratedParties:
  """Already listed customers in their detail form where the provider lists a short one (Fortnox)."""
  return await _hydrate_parties(ResourceType.CUSTOMERS, provider, access_token, provider_company_id, customers, budget_ms)


async def hydrate_suppliers(
  provider: str,
  access_token: str,
  provider_company_id: str | None,
  suppliers: Sequence[dict[str, Any]],
  budget_ms: float = DEFAULT_HYDRATION_BUDGET_MS,
) -> HydratedParties:
  """The supplier twin of hydrate_customers."""
  return await _hydrate_parties(ResourceType.SUPPLIERS, provider, access_token, provider_company_id, suppliers, budget_ms)
