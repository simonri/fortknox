"""The bokslut checklist (src/lib/bokslut/checklist.ts): the closing steps a redovisningskonsult documents per räkenskapsår
(Reko 760/765), a fixed catalogue in the order of the work with one state row per item in bokslut_checklist_items. Steps
the system can judge (drafts, voucher gaps, trial balance, sign-offs through balansdagen, the reskontra tie-outs) are
computed live every time; a stored row overrides them (typically "ej tillämpligt") and records the manual ones."""

from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import EllipsisType
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.rows import pg_error_message
from api.closing import repository
from api.common.db import current_db_context
from api.common.port_stub import PortStub
from api.common.shared_types import AccountingFramework
from api.common.switches.stock_count_switch import stock_count_enabled_for
from api.common.zod import js_trim
from api.companies.accounting_framework import resolve_accounting_framework
from api.companies.permissions import caller_can_write_company
from api.reconciliation.accounts import list_reconciliation_accounts

log = structlog.get_logger("bokslut/checklist")

type ChecklistState = Literal["open", "done", "not_applicable"]
type ChecklistGroup = Literal["avstamning", "periodisering", "vardering", "dispositioner", "kontroll", "rapportering"]


class ChecklistItemDef(TypedDict):
  key: str
  group: ChecklistGroup
  label_sv: str
  label_en: str
  hint_sv: NotRequired[str]
  hint_en: NotRequired[str]
  # True when the system computes the state itself; a stored row still overrides.
  auto: bool
  # Where the work is done.
  href: NotRequired[str]
  # Only under these frameworks: not applicable (computed) in any other year.
  frameworks: NotRequired[list[AccountingFramework]]


class ChecklistItem(ChecklistItemDef):
  # What the system computes, None for manual items or when it could not be computed.
  auto_state: ChecklistState | None
  # The stored row's state, None when nobody has touched the item.
  stored_state: ChecklistState | None
  # stored_state, else auto_state, else open.
  effective_state: ChecklistState
  note: str | None
  done_by: str | None
  done_at: str | None


class ChecklistPeriod(TypedDict):
  id: str
  name: str
  period_start: str
  period_end: str


class ChecklistSummary(TypedDict):
  total: int
  done: int
  not_applicable: int
  open: int


class BokslutChecklist(TypedDict):
  period: ChecklistPeriod
  items: list[ChecklistItem]
  summary: ChecklistSummary


BOKSLUT_CHECKLIST: tuple[ChecklistItemDef, ...] = (
  {
    "key": "bank_signed",
    "group": "avstamning",
    "label_sv": "Bankkonton avstämda och signerade per balansdagen",
    "label_en": "Bank accounts reconciled and signed off as of the balance sheet date",
    "auto": True,
    "href": "/reconciliation",
  },
  {
    "key": "skattekonto_signed",
    "group": "avstamning",
    "label_sv": "Skattekontot avstämt mot Skatteverket och signerat",
    "label_en": "Tax account reconciled against Skatteverket and signed off",
    "auto": True,
    "href": "/reconciliation?account=skattekonto",
  },
  {
    "key": "ar_reconciled",
    "group": "avstamning",
    "label_sv": "Kundfordringar stämda mot kundreskontran",
    "label_en": "Receivables agree with the customer ledger",
    "auto": True,
    "href": "/reconciliation?account=manual%3A1510",
  },
  {
    "key": "ap_reconciled",
    "group": "avstamning",
    "label_sv": "Leverantörsskulder stämda mot leverantörsreskontran",
    "label_en": "Payables agree with the supplier ledger",
    "auto": True,
    "href": "/reconciliation?account=manual%3A2440",
  },
  {
    "key": "balance_accounts_signed",
    "group": "avstamning",
    "label_sv": "Övriga balanskonton avstämda mot underlag och signerade",
    "label_en": "Other balance sheet accounts reconciled against documents and signed off",
    "auto": True,
    "href": "/reconciliation",
  },
  {
    "key": "underlag_attached",
    "group": "avstamning",
    "label_sv": "Underlag bifogat till avstämningarna (kontoutdrag, engagemangsbesked, reskontralistor)",
    "label_en": "Supporting documents attached to the reconciliations (statements, engagement letters, ledger lists)",
    "auto": False,
    "href": "/reconciliation",
  },
  {
    "key": "vat_settled",
    "group": "avstamning",
    "label_sv": "Momskontona avstämda mot lämnade deklarationer",
    "label_en": "VAT accounts agree with the filed returns",
    "auto": False,
    "href": "/reports/vat-declaration",
  },
  {
    "key": "accruals_posted",
    "group": "periodisering",
    "label_sv": "Periodiseringar bokförda (förutbetalda och upplupna poster)",
    "label_en": "Accruals and deferrals posted",
    "auto": False,
    "href": "/bookkeeping/year-end/periodisering",
  },
  {
    "key": "vacation_liability",
    "group": "periodisering",
    "label_sv": "Semesterlöneskuld och sociala avgifter på den avstämda",
    "label_en": "Vacation liability and its social fees reconciled",
    "auto": False,
    "href": "/reconciliation?account=manual%3A2920",
  },
  {
    "key": "inventory_valued",
    "group": "vardering",
    "label_sv": "Varulager inventerat och värderat (LVP)",
    "label_en": "Inventory counted and valued (lower of cost or market)",
    "auto": False,
  },
  {
    "key": "doubtful_receivables",
    "group": "vardering",
    "label_sv": "Osäkra kundfordringar bedömda och nedskrivna vid behov",
    "label_en": "Doubtful receivables assessed and written down where needed",
    "auto": False,
  },
  {
    "key": "depreciation_posted",
    "group": "vardering",
    "label_sv": "Avskrivningar bokförda enligt anläggningsregistret",
    "label_en": "Depreciation posted per the fixed asset register",
    "auto": False,
    "href": "/bookkeeping/year-end",
  },
  {
    "key": "impairment_indications",
    "group": "vardering",
    "label_sv": "Prövat om någon anläggningstillgång behöver skrivas ned (värdenedgång som kan antas bestå) och nedskrivningar bokförda",
    "label_en": "Checked whether any fixed asset needs a write-down (a decline in value expected to last) and write-downs posted",
    "hint_sv": (
      "ÅRL 4 kap. 5 §, K3 27.3: indikationer som skada, föråldring, fallande marknadsvärde eller lägre avkastning. Görs per tillgång under "
      "Anläggningstillgångar."
    ),
    "hint_en": "ÅRL 4 kap. 5 §, K3 27.3: indications such as damage, obsolescence, a falling market value or lower returns. Done per asset under Fixed assets.",
    "auto": False,
    "href": "/assets",
  },
  {
    "key": "k3_transition",
    "group": "vardering",
    "label_sv": "Övergången till K3 genomförd, om tidigare årsredovisningar upprättades enligt K2",
    "label_en": "Transition to K3 completed, if earlier annual reports were prepared under K2",
    "hint_sv": (
      "K3 kapitel 35: komponentuppdelning vid övergången (35.18), uppskjuten skatt i ingångsbalansen eller lättnadsregeln 35.27, justeringar mot "
      "eget kapital i första K3-året (35.11)."
    ),
    "hint_en": (
      "K3 chapter 35: component split at the transition (35.18), opening deferred tax or the 35.27 relief, adjustments against equity in the first "
      "K3 year (35.11)."
    ),
    "auto": False,
    "href": "/bookkeeping/year-end",
    "frameworks": ["k3"],
  },
  {
    "key": "depreciation_review",
    "group": "vardering",
    "label_sv": "Nyttjandeperioder, restvärden och avskrivningsmetoder omprövade",
    "label_en": "Useful lives, residual values and depreciation methods reviewed",
    "hint_sv": "K3 17.15, 17.17 och 17.20: en ändring gäller framåt (K3 10.9) och planeras om från det som återstår.",
    "hint_en": "K3 17.15, 17.17 and 17.20: a change applies prospectively (K3 10.9) and the rest is planned from what is left.",
    "auto": False,
    "href": "/assets",
    "frameworks": ["k3"],
  },
  {
    "key": "component_review",
    "group": "vardering",
    "label_sv": "Komponentuppdelningen kontrollerad för väsentliga tillgångar, utbytta delar borttagna",
    "label_en": "Component breakdown checked for significant assets, replaced parts derecognised",
    "hint_sv": "K3 17.4, 17.5 och 17.21A.",
    "hint_en": "K3 17.4, 17.5 and 17.21A.",
    "auto": False,
    "href": "/assets",
    "frameworks": ["k3"],
  },
  {
    "key": "deferred_tax",
    "group": "dispositioner",
    "label_sv": "Uppskjuten skatt beräknad på temporära skillnader och bokförd",
    "label_en": "Deferred tax calculated on temporary differences and posted",
    "hint_sv": "K3 kap. 29. Obeskattade reserver redovisas brutto i juridisk person (K3 29.37).",
    "hint_en": "K3 chapter 29. Untaxed reserves stay gross in the legal entity (K3 29.37).",
    "auto": False,
    "href": "/bookkeeping/year-end",
    "frameworks": ["k3"],
  },
  {
    "key": "dispositions_posted",
    "group": "dispositioner",
    "label_sv": "Bokslutsdispositioner bokförda (periodiseringsfond, överavskrivningar)",
    "label_en": "Appropriations posted (tax allocation reserve, excess depreciation)",
    "auto": False,
    "href": "/bookkeeping/year-end",
  },
  {
    "key": "tax_provision",
    "group": "dispositioner",
    "label_sv": "Årets skatt beräknad och bokförd",
    "label_en": "Current tax calculated and posted",
    "auto": False,
    "href": "/bookkeeping/year-end",
  },
  {
    "key": "no_drafts",
    "group": "kontroll",
    "label_sv": "Inga utkast kvar i perioden",
    "label_en": "No draft entries left in the period",
    "auto": True,
    "href": "/bookkeeping?status=draft",
  },
  {
    "key": "voucher_gaps_explained",
    "group": "kontroll",
    "label_sv": "Luckor i verifikationsnummerserien förklarade",
    "label_en": "Voucher number gaps explained",
    "auto": True,
  },
  {
    "key": "trial_balance_balanced",
    "group": "kontroll",
    "label_sv": "Saldobalansen balanserar",
    "label_en": "The trial balance balances",
    "auto": True,
    "href": "/reports/saldobalans",
  },
  {
    "key": "annual_accounts_reviewed",
    "group": "rapportering",
    "label_sv": "Årsbokslut eller årsredovisning upprättat och granskat",
    "label_en": "Annual accounts or annual report prepared and reviewed",
    "auto": False,
    "href": "/bookkeeping/year-end/arsredovisning",
  },
)

# The stock count page under bokslut.
STOCK_COUNT_HREF = "/bookkeeping/year-end/inventering"

_NOTE_MAX_LENGTH = 2000


@dataclass(frozen=True)
class ChecklistReadiness:
  """The part of the readiness validation the computed items read."""

  draft_count: int
  unexplained_gaps: int
  trial_balance_balanced: bool


class BokslutChecklistError(Exception):
  """A refused checklist write with its code (UNKNOWN_ITEM, INVALID_STATE or NOTE_TOO_LONG)."""

  name = "BokslutChecklistError"

  def __init__(self, message: str, code: Literal["UNKNOWN_ITEM", "INVALID_STATE", "NOTE_TOO_LONG"]) -> None:
    super().__init__(message)
    self.code = code


# ── Computed states and assembly ─────────────────────────────────


def compute_auto_states(
  accounts: Sequence[Mapping[str, Any]] | None, readiness: ChecklistReadiness | None, period_end: str, framework: AccountingFramework | None = None
) -> dict[str, ChecklistState]:
  """The computed states from the reconciliation list and the readiness counts. An input that could not be read is None and
  leaves its items out; without the year's framework no step is ruled out."""
  states: dict[str, ChecklistState] = {}
  if framework:
    states |= {item["key"]: "not_applicable" for item in BOKSLUT_CHECKLIST if "frameworks" in item and framework not in item["frameworks"]}
  if accounts is not None:
    states |= {
      "bank_signed": _all_signed((a for a in accounts if a["kind"] == "bank" and not a["superseded_by"]), period_end),
      "skattekonto_signed": _all_signed((a for a in accounts if a["kind"] == "skattekonto"), period_end),
      "ar_reconciled": _tie_out(accounts, "1510", period_end),
      "ap_reconciled": _tie_out(accounts, "2440", period_end),
      "balance_accounts_signed": _all_signed((a for a in accounts if a["kind"] == "manual"), period_end),
    }
  if readiness is not None:
    states |= {
      "no_drafts": _done_if(readiness.draft_count == 0),
      "voucher_gaps_explained": _done_if(readiness.unexplained_gaps == 0),
      "trial_balance_balanced": _done_if(readiness.trial_balance_balanced),
    }
  return states


def _done_if(holds: bool) -> ChecklistState:
  return "done" if holds else "open"


def _signed(account: Mapping[str, Any], through: str) -> bool:
  return account["signed_off_through"] is not None and account["signed_off_through"] >= through


def _all_signed(accounts: Iterable[Mapping[str, Any]], through: str) -> ChecklistState:
  signed = [_signed(account, through) for account in accounts]
  return _done_if(all(signed)) if signed else "not_applicable"


def _tie_out(accounts: Sequence[Mapping[str, Any]], account_number: str, through: str) -> ChecklistState:
  account = next((a for a in accounts if a["kind"] == "manual" and a["account_number"] == account_number), None)
  if account is None:
    return "not_applicable"
  return _done_if(_signed(account, through) or (account["status"] or {}).get("state") == "reconciled")


def assemble_checklist(period: ChecklistPeriod, auto_states: Mapping[str, ChecklistState], rows: Sequence[Mapping[str, Any]]) -> BokslutChecklist:
  """The catalogue with the computed states and the stored rows merged in."""
  by_key = {row["item_key"]: row for row in rows}
  items = [_item(definition, auto_states, by_key.get(definition["key"])) for definition in BOKSLUT_CHECKLIST]
  states = [item["effective_state"] for item in items]
  summary = ChecklistSummary(total=len(items), done=states.count("done"), not_applicable=states.count("not_applicable"), open=states.count("open"))
  return BokslutChecklist(period=period, items=items, summary=summary)


def _item(definition: ChecklistItemDef, auto_states: Mapping[str, ChecklistState], row: Mapping[str, Any] | None) -> ChecklistItem:
  # A framework-scoped step is computed as not applicable in other years.
  auto = auto_states.get(definition["key"]) if definition["auto"] or "frameworks" in definition else None
  stored = row["state"] if row else None
  return {
    **definition,
    "auto_state": auto,
    "stored_state": stored,
    "effective_state": stored or auto or "open",
    "note": row["note"] if row else None,
    "done_by": row["done_by"] if row else None,
    "done_at": row["done_at"] if row else None,
  }


# ── Reads and writes ─────────────────────────────────────────────


async def build_bokslut_checklist(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  fiscal_period_id: str,
  *,
  readiness: ChecklistReadiness | EllipsisType | None = ...,
  accounts: Awaitable[Sequence[Mapping[str, Any]]] | None = None,
) -> BokslutChecklist | None:
  """The checklist for one period, None when the period is not this company's.

  `readiness`: the wizard's validation when the caller holds it, None to leave those items uncomputed; validated here when
  left out. `accounts`: the period's reconciliation list (list_reconciliation_accounts over the period, today = period_end)
  when the caller reads it anyway. The live inputs are advisory: a failed read leaves its items without a computed state
  rather than hiding the checklist."""
  try:
    period = await repository.fiscal_period_or_raise(session, company_id, UUID(fiscal_period_id))
  except DBAPIError as error:
    raise RuntimeError(f"Kunde inte hämta räkenskapsår: {pg_error_message(error)}") from error
  if period is None:
    return None
  try:
    rows = await repository.checklist_rows(session, company_id, UUID(period.id))
  except DBAPIError as error:
    raise RuntimeError(f"Kunde inte hämta bokslutschecklistan: {pg_error_message(error)}") from error

  reconciled = await _advisory(
    session,
    "reconciliation accounts",
    company_id,
    period.id,
    accounts or list_reconciliation_accounts(session, company_id, today=period.period_end, window_from=period.period_start, window_to=period.period_end),
  )
  if isinstance(readiness, EllipsisType):
    readiness = await _advisory(session, "readiness", company_id, period.id, _validated_readiness(session, company_id, user_id, period.id))
  framework = await _advisory(session, "framework", company_id, period.id, resolve_accounting_framework(session, company_id, period.id))

  checklist = assemble_checklist(
    ChecklistPeriod(id=period.id, name=period.name, period_start=period.period_start, period_end=period.period_end),
    compute_auto_states(reconciled, readiness, period.period_end, framework),
    rows,
  )
  # Where the stock count is on, the inventory step leads to it; signing a count marks the step done
  # (lib/bokslut/stock-count/signing.ts).
  if stock_count_enabled_for(str(company_id)):
    for item in checklist["items"]:
      if item["key"] == "inventory_valued":
        item["href"] = STOCK_COUNT_HREF
  return checklist


async def _validated_readiness(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> ChecklistReadiness:
  from api.bookkeeping.year_end_service import validate_year_end_readiness  # which imports closing's service

  validation = await validate_year_end_readiness(session, company_id, user_id, fiscal_period_id)
  return ChecklistReadiness(validation["draftCount"], len(validation["unexplainedGaps"]), validation["trialBalanceBalanced"])


async def _advisory[Read](session: AsyncSession, what: str, company_id: UUID, fiscal_period_id: str, read: Awaitable[Read]) -> Read | None:
  try:
    async with session.begin_nested():
      return await read
  except PortStub:
    raise
  except Exception as error:
    log.warning(f"{what} unavailable for checklist", companyId=str(company_id), fiscalPeriodId=fiscal_period_id, error=str(error))
    return None


async def set_checklist_item(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Store one item's state ({item_key, state, note}) as the acting user; returns the stored row."""
  item_key, state = input_["item_key"], input_["state"]
  if all(item["key"] != item_key for item in BOKSLUT_CHECKLIST):
    raise BokslutChecklistError("Okänt steg i checklistan.", "UNKNOWN_ITEM")
  if state not in ("open", "done", "not_applicable"):
    raise BokslutChecklistError("Ogiltigt läge.", "INVALID_STATE")
  note = js_trim(input_.get("note") or "") or None
  if note and len(note.encode("utf-16-le", "surrogatepass")) // 2 > _NOTE_MAX_LENGTH:
    raise BokslutChecklistError("Noteringen är för lång.", "NOTE_TOO_LONG")
  await _assert_may_tick(session, company_id, user_id)
  now = datetime.now(UTC)
  done = state != "open"
  try:
    async with session.begin_nested():
      return await repository.upsert_checklist_item(
        session,
        {
          "company_id": company_id,
          "fiscal_period_id": UUID(fiscal_period_id),
          "item_key": item_key,
          "state": state,
          "note": note,
          "done_by": user_id if done else None,
          "done_at": now if done else None,
          "updated_by": user_id,
          "updated_at": now,
        },
      )
  except DBAPIError as error:
    raise RuntimeError(f"Kunde inte spara checklistan: {pg_error_message(error)}") from error


async def _assert_may_tick(session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
  """The table's insert and update policies: a writing member of the company, signing as themselves."""
  context = current_db_context(session)
  if context is None or context.user_id is None:
    return
  if context.user_id != user_id or not await caller_can_write_company(session, company_id):
    raise RpcError('new row violates row-level security policy for table "bokslut_checklist_items"', "42501")
