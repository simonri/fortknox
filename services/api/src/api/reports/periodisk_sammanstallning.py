"""The periodisk sammanställning, SKV 5740 (port of src/lib/reports/periodisk-sammanstallning.ts): the per-buyer breakdown of the
momsdeklaration's rutor 35 (varor, BAS 3108), 38 (trepartshandel, 3107) and 39 (tjänster, 3308).

It reads the same account-to-ruta mapping the declaration does, the company's own momskod on an account included (crm#1336):
every line the declaration counts there is either filed under a buyer or reported, never dropped. The invoice behind a posting
is found through every link the register keeps, its storno and rättelse chain included (#2298, #2351), so a makulerad sale nets
to zero here as it does in ruta 39. A posting no invoice points at has no buyer to file it under: an UNATTRIBUTED_EU_SALE,
blocking on ruta 35 and 38 (goods are always reported per buyer), a warning on ruta 39.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_entries_with_account_lines
from api.bookkeeping.journal_entry_references import INVOICE_SOURCED_ENTRY_TYPES, get_invoices_explaining_journal_entries
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.format import format_currency, format_whole_kr
from api.money import from_double, js_math_round, js_round2, to_double
from api.parties.collation import en_key
from api.reports import vat_declaration, vat_revenue_accounts
from api.reports.period_dates import calculate_period_dates, format_period_label
from api.reports.vat_accounts import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.vat.country_codes import normalize_country_code
from api.vat.declaration_totals_rpc import get_vat_ruta_source_lines

type Entry = Mapping[str, Any]
type Finding = dict[str, Any]
type Line = tuple[Entry, Mapping[str, Any], str]
"""A line on a PS account, with its verifikat and its bucket."""

_ZERO = Decimal(0)
_EU_COUNTRIES = frozenset(
  ("AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR", "GR", "HR", "HU")
  + ("IE", "IT", "LT", "LU", "LV", "MT", "NL", "PL", "PT", "RO", "SE", "SI", "SK")
)
_BUCKET_OF_BOX = {"ruta39": "services", "ruta35": "goods", "ruta38": "triangulation"}
_RUTA_OF_BUCKET = {"services": "39", "goods": "35", "triangulation": "38"}
_BUCKET_LABELS = {"services": "tjänster", "goods": "varor", "triangulation": "trepartshandel"}
_SOURCE_LINES_PAGE = 500  # get_vat_ruta_source_lines caps a page at 501 rows.
_VIES_VALID_FOR = timedelta(days=30)
_COUNTRY_PREFIX = re.compile(r"[A-Z]{2}")


def _vat_country(iso: str) -> str:
  """Skatteverket uses EL for Greece; ISO uses GR."""
  return "EL" if iso == "GR" else iso.upper()


def _compact(raw: str | None) -> str:
  return re.sub(r"\s+", "", raw or "").upper()


def normalize_vat_number(raw: str | None) -> str:
  """normalizeVatNumber: without spaces and without its country prefix, in upper case."""
  compact = _compact(raw)
  return compact[2:] if _COUNTRY_PREFIX.match(compact) else compact


def _whole(amount: Decimal) -> Decimal:
  """Math.round, a -0 as 0."""
  return from_double(js_math_round(to_double(amount)) or 0.0)


def _net(line: Mapping[str, Any]) -> Decimal:
  return Decimal(str(line["credit_amount"] or 0)) - Decimal(str(line["debit_amount"] or 0))


def _voucher_label(entry: Entry) -> str:
  return format_voucher(entry) if entry["voucher_number"] else entry["id"]


@dataclass(frozen=True)
class _Ledger:
  buckets: Mapping[str, str]
  """The company's PS accounts and the bucket each feeds, resolved as the declaration resolves its rutor."""
  entries: Sequence[Entry]
  invoice_ids: Mapping[str, list[str]]

  def lines(self) -> Iterable[Line]:
    for entry in self.entries:
      for line in entry["lines"]:
        if bucket := self.buckets.get(line["account_number"]):
          yield entry, line, bucket

  def has_no_buyer(self, entry: Entry) -> bool:
    """A manual, imported or bank-booked verifikat no register invoice points at. The engine's own entries never qualify: one
    whose invoice is gone is a data defect (CUSTOMER_NOT_FOUND)."""
    return not self.invoice_ids.get(entry["id"]) and (entry["source_type"] or "") not in INVOICE_SOURCED_ENTRY_TYPES


async def _load_ledger(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> _Ledger:
  dynamic = await vat_revenue_accounts.fetch_dynamic_vat_accounts(session, company_id)
  fixed = {account: mapping for account, mapping in vat_declaration.ACCOUNT_RUTA.items() if account not in dynamic["explicitAccounts"]}
  mappings: dict[str, Any] = {**fixed, **dynamic["mappingByAccount"]}
  buckets = {account: _BUCKET_OF_BOX[mapping["box"]] for account, mapping in mappings.items() if mapping["box"] in _BUCKET_OF_BOX}
  entries: list[Any] = await fetch_entries_with_account_lines(
    session,
    UUID(str(company_id)),
    start=date.fromisoformat(start),
    end=date.fromisoformat(end),
    accounts=list(buckets),
    statuses=["posted", "reversed"],
    all_lines=False,
  )
  return _Ledger(buckets, entries, await get_invoices_explaining_journal_entries(session, company_id, entries))


async def _declared_entry_ids(session: AsyncSession, company_id: UUID | str, start: str, end: str, accounts: list[str]) -> set[str]:
  """The verifikat the momsdeklaration counts on these accounts, through the ruta drill-down's own read: it drops what the
  figure drops (the posted bokslut, momsredovisningar, the kontantmetod cut-off reversals) and nothing else."""
  ids: set[str] = set()
  cursor: dict[str, Any] = {}
  while True:
    rows = await get_vat_ruta_source_lines(
      session,
      UUID(str(company_id)),
      date.fromisoformat(start),
      date.fromisoformat(end),
      accounts,
      VAT_ACCOUNTS,
      VAT_SETTLEMENT_NET_ACCOUNTS,
      **cursor,
      limit=_SOURCE_LINES_PAGE,
    )
    ids.update(str(row["journal_entry_id"]) for row in rows)
    if len(rows) < _SOURCE_LINES_PAGE:
      return ids
    last = rows[-1]
    cursor = {
      "cursor_date": last["entry_date"],
      "cursor_voucher_number": last["voucher_number"],
      "cursor_entry_id": last["journal_entry_id"],
      "cursor_line_id": last["line_id"],
    }


def _chain_root(entry: Entry, by_id: Mapping[str, Entry]) -> Entry:
  """The entry a storno or rättelse chain starts at within the period: the three are one sale and net together."""
  seen = {entry["id"]}
  while (parent := by_id.get(entry["reverses_id"] or entry["correction_of_id"] or "")) is not None and parent["id"] not in seen:
    seen.add(parent["id"])
    entry = parent
  return entry


def _unattributed_warnings(lines: Iterable[Line], by_id: Mapping[str, Entry]) -> list[Finding]:
  """One UNATTRIBUTED_EU_SALE per sale (chain) and account; a chain that nets to zero is in neither figure."""
  groups: dict[tuple[str, str], tuple[str, list[tuple[Entry, Decimal]]]] = {}
  for entry, line, bucket in lines:
    key = (_chain_root(entry, by_id)["id"], line["account_number"])
    groups.setdefault(key, (bucket, []))[1].append((entry, _net(line)))
  warnings: list[Finding] = []
  for (_, account), (bucket, found) in groups.items():
    amount = js_round2(sum((net for _, net in found), _ZERO))
    if amount == 0:
      continue
    members = sorted({entry["id"]: entry for entry, _ in found}.values(), key=lambda e: (e["entry_date"], e["voucher_number"] or 0))
    # The verifikat to act on: the latest one still posted (a correction rather than the original it replaced).
    live = ([e for e in members if e["status"] == "posted"] or members)[-1]
    what = (
      f"Verifikat {', '.join(_voucher_label(e) for e in members)} ({live['entry_date']}) bokför {format_currency(amount)} "
      + f"på konto {account} (ruta {_RUTA_OF_BUCKET[bucket]}) utan någon kundfaktura som anger köparens VAT-nummer"
    )
    services = bucket == "services"
    warnings.append(
      {
        # A service is owed a row only when the buyer has a VAT number and it is taxed in the buyer's country, so ruta 39 may
        # legitimately differ from the list; the exemption of a goods sale rests on its row.
        "level": "warning" if services else "error",
        "code": "UNATTRIBUTED_EU_SALE",
        "message": f"{what}, så sammanställningen kan vara ofullständig. Om köparen har ett VAT-nummer och tjänsten "
        + "beskattas i köparens land ska köparen redovisas: koppla verifikatet till kundfakturan, eller lägg till "
        + "raden i Skatteverkets e-tjänst."
        if services
        else f"{what}. Försäljningen ingår i momsdeklarationen men saknas i sammanställningen, och en EU-varuförsäljning "
        + "ska alltid redovisas per köpare. Koppla verifikatet till kundfakturan, eller lämna sammanställningen i "
        + "Skatteverkets e-tjänst och ta med köparen där.",
        "journalEntryId": live["id"],
        "voucher": _voucher_label(live),
        "ruta": _RUTA_OF_BUCKET[bucket],
        "resolveWith": "register_booked_invoice",
        "amount": amount,
      }
    )
  return warnings


async def _declared_unattributed_warnings(
  session: AsyncSession, company_id: UUID | str, start: str, end: str, ledger: _Ledger, unattributed: list[Line]
) -> list[Finding]:
  """What the PS cannot file but the declaration counts (crm#1336). The declaration decides which verifikat count (the posted
  bokslut zeroing 3308 is no sale), and is asked only when an amount is left."""
  by_id = {entry["id"]: entry for entry in ledger.entries}
  if not _unattributed_warnings(unattributed, by_id):
    return []
  declared = await _declared_entry_ids(session, company_id, start, end, list(ledger.buckets))
  return _unattributed_warnings([line for line in unattributed if line[0]["id"] in declared], by_id)


async def find_unattributed_eu_sales(session: AsyncSession, company_id: UUID | str, start: str, end: str) -> list[Finding]:
  """findUnattributedEuSales: the UNATTRIBUTED_EU_SALE findings of any date range. The VAT close check reads them for its
  momsperiod, so "can I close" and the PS never disagree (crm#1362)."""
  ledger = await _load_ledger(session, company_id, start, end)
  unattributed = [line for line in ledger.lines() if ledger.has_no_buyer(line[0])]
  return await _declared_unattributed_warnings(session, company_id, start, end, ledger, unattributed)


@dataclass
class _Row:
  country: str
  vat_number: str
  customer_id: str | None
  customer_name: str | None
  amounts: dict[str, Decimal] = field(default_factory=lambda: {"services": _ZERO, "goods": _ZERO, "triangulation": _ZERO})
  blocking: bool = False
  saw_activity: bool = False


class _Rows:
  def __init__(self) -> None:
    self.by_key: dict[tuple[str, str, str], _Row] = {}

  def add(self, country: str, vat_number: str, customer: Mapping[str, Any] | None, bucket: str, amount: Decimal, *, blocking: bool) -> None:
    customer_id, name = (customer["id"], customer["name"]) if customer else (None, None)
    row = self.by_key.setdefault((country, vat_number, customer_id or ""), _Row(country, vat_number, customer_id, name))
    row.amounts[bucket] += amount
    row.saw_activity = row.saw_activity or amount != 0
    row.blocking = row.blocking or blocking


async def _invoice_customers(session: AsyncSession, company_id: UUID | str, invoice_ids: Iterable[str]) -> dict[str, dict[str, Any] | None]:
  """The buyer of each register invoice, None for an invoice without a customer; an unknown invoice is absent."""
  rows = await session.execute(
    text("""
      SELECT i.id::text AS invoice_id, c.id::text AS id, c.name, c.country, c.vat_number, c.vat_number_validated, c.vat_number_validated_at
      FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
      WHERE i.company_id = CAST(:c AS uuid) AND i.id = ANY(CAST(:ids AS uuid[]))
    """),
    {"c": str(company_id), "ids": sorted(set(invoice_ids))},
  )
  return {row["invoice_id"]: dict(row) if row["id"] else None for row in rows.mappings()}


def _identity(customers: Mapping[str, Mapping[str, Any] | None], invoice_id: str) -> str:
  """Who an invoice is filed under: two invoices agree only when the customer, country and VAT number all do."""
  customer = customers.get(invoice_id)
  if not customer:
    return f"unknown:{invoice_id}"
  return f"{customer['id']}|{(customer['country'] or '').strip().upper()}|{normalize_vat_number(customer['vat_number'])}"


def _buyer_warnings(customer: Mapping[str, Any], country: str, account: str, invoice_id: str, amount: Decimal, now: datetime) -> tuple[list[Finding], bool]:
  """The findings on the buyer of one line, and whether one of them blocks its row."""
  name, vat_number = customer["name"], _compact(customer["vat_number"])
  who = {"customerId": customer["id"], "customerName": name}
  on_invoice = {**who, "invoiceId": invoice_id}
  warnings: list[Finding] = []
  blocking = False
  if not country:
    message = f'Kund "{name}" saknar land. Uppdatera kunden innan CSV laddas ner.'
    warnings.append({"level": "error", "code": "MISSING_COUNTRY", "message": message, **on_invoice, "amount": amount})
    blocking = True
  elif country not in _EU_COUNTRIES:
    message = f'Konto {account} men kund "{name}" i {country} är inte EU-land. Kontrollera bokföringen.'
    warnings.append({"level": "warning", "code": "NON_EU_COUNTRY_ON_EU_ACCOUNT", "message": message, **on_invoice, "amount": amount})
    blocking = True

  if not normalize_vat_number(vat_number):
    message = f'Kund "{name}" saknar VAT-nummer.'
    return [*warnings, {"level": "error", "code": "MISSING_VAT_NUMBER", "message": message, **on_invoice, "amount": amount}], True
  if country and _COUNTRY_PREFIX.match(vat_number) and vat_number[:2] != _vat_country(country):
    message = f'VAT-nr för "{name}" har prefix {vat_number[:2]} men kunden är registrerad i {country}.'
    warnings.append({"level": "warning", "code": "COUNTRY_PREFIX_MISMATCH", "message": message, **on_invoice})
  validated_at = customer["vat_number_validated_at"]
  if not customer["vat_number_validated"] or validated_at is None or now - validated_at > _VIES_VALID_FOR:
    message = f'Kund "{name}" är inte VIES-validerad (eller validering äldre än 30 dagar). Verifiera mot Skatteverkets VIES-tjänst.'
    warnings.append({"level": "warning", "code": "VIES_UNVALIDATED", "message": message, **who})
  return warnings, blocking


async def generate_periodisk_sammanstallning(session: AsyncSession, company_id: UUID | str, period_type: str, year: int, period: int) -> dict[str, Any]:
  """generatePeriodiskSammanstallning: the EU sales per buyer of a month ('monthly') or quarter ('quarterly'), a
  PeriodiskSammanstallningReport under its TS keys."""
  if period_type not in ("monthly", "quarterly"):
    raise ValueError(f"Invalid PS periodType: {period_type}")
  if not 1 <= period <= (12 if period_type == "monthly" else 4):
    raise ValueError(f"Invalid {period_type} period: {period}")
  start, end = calculate_period_dates(period_type, year, period)  # type: ignore[arg-type]
  ledger = await _load_ledger(session, company_id, start, end)
  customers = await _invoice_customers(session, company_id, (i for ids in ledger.invoice_ids.values() for i in ids))

  rows, warnings, now = _Rows(), [], datetime.now(UTC)
  goods_seen = False
  mixed: set[str] = set()
  unattributed: list[Line] = []
  for entry, line, bucket in ledger.lines():
    if ledger.has_no_buyer(entry):
      unattributed.append((entry, line, bucket))
      continue
    goods_seen = goods_seen or bucket != "services"
    invoice_ids = ledger.invoice_ids.get(entry["id"], [])
    # One posting, several invoices: fine while they are the same customer. The ledger cannot split the line per customer when
    # they are not, so the verifikat stays out of the file and blocks it, once.
    buyers = {_identity(customers, i) for i in invoice_ids}
    if len(buyers) > 1:
      if entry["id"] not in mixed:
        mixed.add(entry["id"])
        message = (
          f"Verifikat {_voucher_label(entry)} är kopplat till fakturor från {len(buyers)} olika kunder "
          + "och kan inte fördelas per kund i sammanställningen. Kontrollera kopplingarna innan inlämning."
        )
        amount = sum((_net(ln) for ln in entry["lines"]), _ZERO)
        warnings.append({"level": "error", "code": "MIXED_CUSTOMER_SETTLEMENT", "message": message, "journalEntryId": entry["id"], "amount": amount})
      continue

    net = _net(line)
    customer = customers.get(invoice_ids[0]) if invoice_ids else None
    if customer is None:
      message = "Kund saknas på faktura. Kontakta support innan inlämning."
      known = {"invoiceId": invoice_ids[0]} if invoice_ids and invoice_ids[0] in customers else {}
      warnings.append({"level": "error", "code": "CUSTOMER_NOT_FOUND", "message": message, **known, "amount": net})
      rows.add("??", "??", None, bucket, net, blocking=True)
      continue
    # A country name the register knows becomes its code; an unknown one is kept as typed so the warning names it.
    country = normalize_country_code(customer["country"]) or (customer["country"] or "").strip().upper()
    found, blocking = _buyer_warnings(customer, country, line["account_number"], invoice_ids[0], net, now)
    warnings += found
    vat_country = _vat_country(country) if country else "??"
    rows.add(vat_country, normalize_vat_number(customer["vat_number"]) or "??", customer, bucket, net, blocking=blocking)

  warnings += await _declared_unattributed_warnings(session, company_id, start, end, ledger, unattributed)
  if goods_seen and period_type == "quarterly":
    warnings.append(
      {
        "level": "error",
        "code": "GOODS_SOLD_WITH_QUARTERLY_PERIOD",
        "message": "Du har varuförsäljning i perioden. Periodisk sammanställning för varor ska "
        + "rapporteras månadsvis (35 kap. 2 § SFL). Byt period eller kontakta Skatteverket.",
      }
    )

  listed: list[dict[str, Any]] = []
  for row in rows.by_key.values():
    amounts = {bucket: _whole(amount) for bucket, amount in row.amounts.items()}
    if not any(amounts.values()):
      if row.saw_activity:
        message = (
          f'Kund "{row.vat_number if row.customer_name is None else row.customer_name}" nettar till 0 kr för perioden '
          + "(kreditfaktura eller makulering tar ut originalet). Exkluderad från filen."
        )
        who = {} if row.customer_id is None else {"customerId": row.customer_id, "customerName": row.customer_name}
        warnings.append({"level": "warning", "code": "ZERO_NET_EXCLUDED", "message": message, **who})
      continue
    listed.append(
      {
        "country": row.country,
        "vatNumber": row.vat_number,
        **amounts,
        "customerId": row.customer_id,
        "customerName": row.customer_name,
        "hasBlockingIssue": row.blocking,
      }
    )
  key = await en_key([text for row in listed for text in (row["country"], row["vatNumber"])], session)
  listed.sort(key=lambda row: (key(row["country"]), key(row["vatNumber"])))

  totals = {bucket: sum((row[bucket] for row in listed), _ZERO) for bucket in _RUTA_OF_BUCKET}
  return {
    "period": {"type": period_type, "year": year, "period": period, "start": start, "end": end, "label": format_period_label(period_type, year, period)},  # type: ignore[arg-type]
    "rows": listed,
    "warnings": warnings,
    "totals": {**totals, "grand": sum(totals.values(), _ZERO), "rowCount": len(listed)},
    "reconciliation": {"ruta39": None, "ruta35": None, "ruta38": None, "matches": None, "tolerance": max(1, (len(listed) + 1) // 2)},
  }


def reconciliation_warnings(report: Mapping[str, Any], rutor: Mapping[str, Any]) -> list[Finding]:
  """reconciliationWarnings: a RUTA_DIFFERENCE per bucket whose total is off its ruta by more than the rounding tolerance,
  naming the verifikat without a buyer on that ruta (crm#1336). Never blocking: the UNATTRIBUTED_EU_SALE findings carry the
  severity per sale."""
  warnings: list[Finding] = []
  for bucket, label in _BUCKET_LABELS.items():
    ruta = _RUTA_OF_BUCKET[bucket]
    listed, declared = report["totals"][bucket], rutor[f"ruta{ruta}"]
    difference = declared - listed
    if abs(difference) <= report["reconciliation"]["tolerance"]:
      continue
    missing = [w for w in report["warnings"] if w["code"] == "UNATTRIBUTED_EU_SALE" and w["ruta"] == ruta]
    if missing:
      named = ", ".join(f"{w.get('voucher') or w.get('journalEntryId')} ({format_currency(w.get('amount') or 0)})" for w in missing)
      which = f" Verifikat utan köparens VAT-nummer: {named}. Registrera kundfakturan mot verifikatet, så redovisas försäljningen under köparen."
    else:
      which = " Kontrollera bokföringen på EU-försäljningskontona."
    message = (
      f"Sammanställningen redovisar {format_whole_kr(listed)} kr i {label} men ruta {ruta} i momsdeklarationen "
      + f"för samma period är {format_whole_kr(declared)} kr, en skillnad på {format_whole_kr(difference)} kr.{which}"
    )
    warnings.append({"level": "warning", "code": "RUTA_DIFFERENCE", "message": message, "ruta": ruta, "amount": difference})
  return warnings


async def reconcile_ps_against_vat_declaration(session: AsyncSession, company_id: UUID | str, report: dict[str, Any]) -> dict[str, Any]:
  """reconcilePsAgainstVatDeclaration: the report with its totals compared with the momsdeklaration's rutor for the same dates,
  as Skatteverket matches them: a quarterly list of a monthly filer against the quarter's three months."""
  period = report["period"]
  declaration = await vat_declaration.calculate_vat_declaration(session, company_id, period["type"], period["year"], period["period"])
  rutor = {ruta: _whole(declaration["rutor"][ruta]) for ruta in ("ruta35", "ruta38", "ruta39")}
  differences = reconciliation_warnings(report, rutor)
  return {
    **report,
    "warnings": [*report["warnings"], *differences],
    "reconciliation": {**rutor, "matches": not differences, "tolerance": report["reconciliation"]["tolerance"]},
  }
