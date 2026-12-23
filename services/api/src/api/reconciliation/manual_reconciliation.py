"""The manual adapter: every other balance account, reconciled against a system specification (reskontra,
semesterskuld) or the balance the signer states (port of src/lib/reconciliation/manual-reconciliation.ts, ported early
by reconciliation.api.01). The balances come from reports' trial balance and the specifications from reports' AR and AP
ledgers and vacation reader (their stubs until reports lands, RULINGS 14), each read as of the balansdag."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.common.dates import today_iso_stockholm
from api.common.logger import create_logger
from api.money import round_ore
from api.reconciliation import db
from api.reconciliation.schemas import manual_account_key
from api.reports import ledgers
from api.reports import service as reports

log = create_logger("reconciliation/manual")

BALANCE_TOLERANCE = Decimal("0.005")

# The control accounts the two reskontra tie-outs specify (BAS 1510 and 2440 in the SE pack).
RECEIVABLES_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "accounts_receivable")
PAYABLES_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "accounts_payable")

SPECIFICATION_PROVIDERS: dict[str, dict[str, str]] = {
  RECEIVABLES_ACCOUNT: {"key": "ar", "label_sv": "Kundreskontra, öppna fakturor", "label_en": "Customer ledger, open invoices"},
  PAYABLES_ACCOUNT: {"key": "ap", "label_sv": "Leverantörsreskontra, öppna fakturor", "label_en": "Supplier ledger, open invoices"},
  "2920": {"key": "vacation", "label_sv": "Semesterlöneskuld enligt lönekörningar", "label_en": "Vacation liability per payroll runs"},
  "2940": {
    "key": "vacation",
    "label_sv": "Sociala avgifter på semesterlöneskuld enligt lönekörningar",
    "label_en": "Social fees on vacation liability per payroll runs",
  },
}


@dataclass
class BalanceSheetSnapshot:
  period: dict[str, Any]
  as_of: str
  rows: dict[str, dict[str, Any]]
  specification_reads: dict[tuple[str, int, str], dict[str, dict[str, Any]]] = field(default_factory=dict, compare=False, repr=False)
  """load_specification_amounts' reads of this snapshot, per company, session and account set."""


async def load_balance_sheet_snapshot(session: AsyncSession, company_id: Any, as_of_date: str) -> BalanceSheetSnapshot | None:
  """The fiscal period covering the date and the class 1-2 balances through it (IB, movement, UB in ledger sign)."""
  d = date.fromisoformat(as_of_date)
  try:
    async with session.begin_nested():
      found = await db.rows(
        session,
        """
        SELECT id, name, period_start, period_end FROM fiscal_periods
         WHERE company_id = CAST(:c AS uuid) AND period_start <= :d AND period_end >= :d
         ORDER BY period_start DESC LIMIT 1
        """,
        {"c": str(company_id), "d": d},
      )
  except Exception as err:
    raise RuntimeError(f"Kunde inte hämta räkenskapsår: {err}") from err
  if not found:
    return None
  period = found[0]
  tb = await reports.generate_trial_balance(session, company_id, period["id"], closing_entry="include", to_date=as_of_date)
  rows: dict[str, dict[str, Any]] = {}
  for r in tb["rows"]:
    if r["account_class"] not in (1, 2):
      continue
    rows[r["account_number"]] = {
      "account_number": r["account_number"],
      "account_name": r["account_name"],
      "opening_balance": round_ore(db.num(r["opening_debit"]) - db.num(r["opening_credit"])),
      "movement": round_ore(db.num(r["period_debit"]) - db.num(r["period_credit"])),
      "closing_balance": round_ore(db.num(r["closing_debit"]) - db.num(r["closing_credit"])),
    }
  return BalanceSheetSnapshot(period=period, as_of=as_of_date, rows=rows)


async def load_specification_amounts(
  session: AsyncSession, company_id: Any, snapshot: BalanceSheetSnapshot, only_accounts: set[str] | None = None
) -> dict[str, dict[str, Any]]:
  """The system specifications per provider account, in ledger sign; a failed provider is left out (logged). One read
  per snapshot and account set: a reader that hands the same snapshot to the account list (the bokslutsbilagor) asks
  for the specifications the list already read."""
  key = (str(company_id), id(session), "*" if only_accounts is None else ",".join(sorted(only_accounts)))
  if key not in snapshot.specification_reads:
    snapshot.specification_reads[key] = await _read_specification_amounts(session, company_id, snapshot, only_accounts)
  return snapshot.specification_reads[key]


async def _read_specification_amounts(
  session: AsyncSession, company_id: Any, snapshot: BalanceSheetSnapshot, only_accounts: set[str] | None
) -> dict[str, dict[str, Any]]:
  out: dict[str, dict[str, Any]] = {}

  def wants(n: str) -> bool:
    return only_accounts is None or n in only_accounts

  if wants(RECEIVABLES_ACCOUNT):
    try:
      async with session.begin_nested():
        r = await ledgers.generate_ar_ledger(session, company_id, snapshot.as_of, strict=True)
      out[RECEIVABLES_ACCOUNT] = {"amount": round_ore(db.num(r["total_outstanding"])), "unconverted_fx_count": r["unconverted_fx_count"]}
    except Exception as err:
      log.warn("AR specification failed", {"companyId": str(company_id), "error": str(err)})
  if wants(PAYABLES_ACCOUNT):
    try:
      async with session.begin_nested():
        r = await ledgers.generate_supplier_ledger(session, company_id, snapshot.as_of, strict=True)
      # Liabilities carry credit balances: negative in ledger sign.
      out[PAYABLES_ACCOUNT] = {"amount": round_ore(-db.num(r["total_outstanding"])), "unconverted_fx_count": r["unconverted_fx_count"]}
    except Exception as err:
      log.warn("AP specification failed", {"companyId": str(company_id), "error": str(err)})
  if wants("2920") or wants("2940"):
    try:
      async with session.begin_nested():
        r = await reports.generate_vacation_liability(session, company_id, snapshot.as_of)
      if wants("2920"):
        out["2920"] = {"amount": round_ore(-db.num(r["totals"]["accruedAmount"])), "unconverted_fx_count": 0}
      if wants("2940"):
        out["2940"] = {"amount": round_ore(-db.num(r["totals"]["accruedAvgifter"])), "unconverted_fx_count": 0}
    except Exception as err:
      log.warn("vacation specification failed", {"companyId": str(company_id), "error": str(err)})
  return out


def _bridge_for(row: dict[str, Any], snapshot: BalanceSheetSnapshot, specification: dict[str, Any] | None) -> list[dict[str, Any]]:
  lines: list[dict[str, Any]] = []
  if specification:
    lines.append(
      {
        "key": "specification",
        "label_sv": f"{specification['label_sv']} per {snapshot.as_of}",
        "label_en": f"{specification['label_en']} as of {snapshot.as_of}",
        "amount": specification["amount"],
        "count": None,
        "items_bucket": None,
      }
    )
  start = snapshot.period["period_start"]
  lines.extend(
    [
      {
        "key": "opening_balance",
        "label_sv": f"Ingående balans {start}",
        "label_en": f"Opening balance {start}",
        "amount": row["opening_balance"],
        "count": None,
        "items_bucket": None,
      },
      {
        "key": "movement",
        "label_sv": f"Förändring t.o.m. {snapshot.as_of}",
        "label_en": f"Movement through {snapshot.as_of}",
        "amount": row["movement"],
        "count": None,
        "items_bucket": None,
      },
      {
        "key": "ledger_balance",
        "label_sv": f"Bokfört på {row['account_number']} per {snapshot.as_of}",
        "label_en": f"Booked on {row['account_number']} as of {snapshot.as_of}",
        "amount": row["closing_balance"],
        "count": None,
        "items_bucket": None,
      },
    ]
  )
  return lines


def build_manual_status(row: dict[str, Any], snapshot: BalanceSheetSnapshot, specifications: dict[str, dict[str, Any]]) -> dict[str, Any]:
  provider = SPECIFICATION_PROVIDERS.get(row["account_number"])
  spec = specifications.get(row["account_number"]) if provider else None
  specification = (
    {
      "provider": provider["key"],
      "label_sv": provider["label_sv"],
      "label_en": provider["label_en"],
      "amount": spec["amount"],
      "unconverted_fx_count": spec["unconverted_fx_count"],
    }
    if provider and spec
    else None
  )
  external = specification["amount"] if specification else None
  difference = None if external is None else round_ore(row["closing_balance"] - external)
  return {
    "account_key": manual_account_key(row["account_number"]),
    "kind": "manual",
    "account_number": row["account_number"],
    "currency": "SEK",
    "window": {"from": snapshot.period["period_start"], "to": snapshot.as_of},
    "as_of": f"{snapshot.as_of}T00:00:00.000Z",
    "stale": False,
    "external_balance": external,
    "ledger_balance": row["closing_balance"],
    "difference": difference,
    "unexplained_difference": difference,
    "is_reconciled": difference is not None and abs(difference) < BALANCE_TOLERANCE,
    "bridge": _bridge_for(row, snapshot, specification),
    "counts": {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0, "matched": 0, "ignored": 0},
    "skattekonto": None,
    "bank": None,
    "manual": {
      "period_id": snapshot.period["id"],
      "period_start": snapshot.period["period_start"],
      "period_end": snapshot.period["period_end"],
      "opening_balance": row["opening_balance"],
      "movement": row["movement"],
      "closing_balance": row["closing_balance"],
      "specification": specification,
    },
  }


async def _resolve_row(session: AsyncSession, company_id: Any, account_number: str, snapshot: BalanceSheetSnapshot) -> dict[str, Any] | None:
  row = snapshot.rows.get(account_number)
  if row:
    return row
  try:
    async with session.begin_nested():
      found = await db.rows(
        session,
        "SELECT account_number, account_name, account_class FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = :n",
        {"c": str(company_id), "n": account_number},
      )
  except Exception as err:
    raise RuntimeError(f"Kunde inte hämta konto: {err}") from err
  account = found[0] if len(found) == 1 else None
  if not account or account["account_class"] not in (1, 2):
    return None
  return {
    "account_number": account["account_number"],
    "account_name": account["account_name"],
    "opening_balance": Decimal(0),
    "movement": Decimal(0),
    "closing_balance": Decimal(0),
  }


async def get_manual_reconciliation_status(
  session: AsyncSession, company_id: Any, account_number: str, *, as_of: str | None = None, today: str | None = None
) -> dict[str, Any] | None:
  """getManualReconciliationStatus: the account's status on the balansdag (default today); None without a covering
  fiscal period or when the account is not a balance account of the chart."""
  today = today or today_iso_stockholm()
  snapshot = await load_balance_sheet_snapshot(session, company_id, as_of or today)
  if not snapshot:
    return None
  row = await _resolve_row(session, company_id, account_number, snapshot)
  if not row:
    return None
  specifications = await load_specification_amounts(session, company_id, snapshot, {account_number}) if account_number in SPECIFICATION_PROVIDERS else {}
  return build_manual_status(row, snapshot, specifications)


def _manual_state(status: dict[str, Any], signed_off_through: str | None, as_of: str) -> dict[str, Any]:
  attested = signed_off_through is not None and signed_off_through >= as_of
  return {
    "state": "reconciled" if attested or status["is_reconciled"] else "open",
    "as_of": status["as_of"],
    "unexplained_difference": status["unexplained_difference"],
    "open_counts": {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0},
  }


async def list_manual_accounts(
  session: AsyncSession,
  company_id: Any,
  *,
  as_of: str,
  exclude: set[str],
  signoffs: dict[str, dict[str, Any] | None],
  with_status: bool = True,
  balance_sheet: BalanceSheetSnapshot | None = None,
) -> list[dict[str, Any]]:
  """listManualAccounts: the balance accounts with a balance or movement (or a sign-off), outside `exclude`, in
  account order. `balance_sheet`: the snapshot through `as_of` when the caller has read it."""
  snapshot = balance_sheet or await load_balance_sheet_snapshot(session, company_id, as_of)
  if not snapshot:
    return []
  candidates: dict[str, dict[str, Any]] = {}
  for row in snapshot.rows.values():
    if row["account_number"] in exclude:
      continue
    if abs(row["closing_balance"]) < BALANCE_TOLERANCE and abs(row["movement"]) < BALANCE_TOLERANCE:
      continue
    candidates[row["account_number"]] = row
  for key, signoff in signoffs.items():
    if not signoff or not key.startswith("manual:"):
      continue
    number = key[len("manual:") :]
    if number in exclude or number in candidates:
      continue
    candidates[number] = snapshot.rows.get(number) or {
      "account_number": number,
      "account_name": f"Konto {number}",
      "opening_balance": Decimal(0),
      "movement": Decimal(0),
      "closing_balance": Decimal(0),
    }
  provider_accounts = {n for n in candidates if n in SPECIFICATION_PROVIDERS}
  specifications = await load_specification_amounts(session, company_id, snapshot, provider_accounts) if with_status and provider_accounts else {}

  out: list[dict[str, Any]] = []
  for row in sorted(candidates.values(), key=lambda r: r["account_number"]):
    key = manual_account_key(row["account_number"])
    signed = (signoffs.get(key) or {}).get("through_date")
    status = build_manual_status(row, snapshot, specifications) if with_status else None
    out.append(
      {
        "account_key": key,
        "kind": "manual",
        "account_number": row["account_number"],
        "name": row["account_name"],
        "currency": "SEK",
        "logo_url": None,
        "source": {"type": "manual", "synced_at": None, "stale": False},
        "status": _manual_state(status, signed, as_of) if status else None,
        "superseded_by": None,
        "signed_off_through": signed,
      }
    )
  return out
