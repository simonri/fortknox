"""The reskontra checks: the open invoices of a register against the booked balance of its control account (port of
src/lib/unexplained/checks/reskontra.ts). Both read the reconciliation the kundreskontra and leverantörsreskontra pages
show ("Avstämning mot 1510", generate_ar_reconciliation; the supplier twin generate_supplier_reconciliation), so the
difference here is the difference a person sees on that card, and the bokslut readiness warns about the same figure.

Basis: every balance sheet account is reconciled against its underlag at the closing (swedish-year-end-closing, Phase 1:
1510 against the kundreskontra, 2440 against the leverantörsreskontra). Under kontantmetoden open invoices reach
1510/2440 only through the bokslut entry, so the check cannot run during the year (the readiness aggregator skips it
the same way).

The explanation names the two classic causes, each a list with handles: open register invoices that no verifikat booked,
and lines on the control accounts this fiscal year from verifikat that no invoice or invoice payment references and that
the invoice engine did not write. What those lists do not cover is the residual, with the reasons it usually has.
"""

# ruff: noqa: E501 - the user-visible and agent-visible sentences are kept on one line, verbatim from the TS

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from api.accounts.account_roles import AccountRole
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.handles import to_handle
from api.money import round_ore
from api.reconciliation import db
from api.reconciliation.unexplained.shared import (
  cannot_check,
  company_facts,
  js_amount,
  kronor,
  no_fiscal_period,
  role_accounts,
  sort_items,
  source_failed,
  status_for,
  sum_ore,
)
from api.reconciliation.unexplained.types import (
  CheckBreakdown,
  CheckContext,
  CheckDefinition,
  CheckItem,
  CheckPart,
  CheckRefusal,
  CheckRun,
  CheckSide,
  CheckSource,
  CheckSubject,
)
from api.reports import general_ledger, ledgers
from api.reports import service as reports
from api.reports.invoice_register_coverage import INVOICE_ENGINE_SOURCE_TYPES
from api.reports.measures.explain import ties_out
from api.reports.measures.params import MeasureFiscalPeriod, fiscal_period_containing

# Öre: both totals are rounded to öre, so any non-zero difference is real.
TOLERANCE = Decimal("0.005")

# The source types the supplier invoice flows write (registration, payment, credit): their lines on the payables account
# are the register's own bookkeeping. The customer side has the same list in api.reports.invoice_register_coverage.
SUPPLIER_INVOICE_ENGINE_SOURCE_TYPES = frozenset(
  {
    "supplier_invoice_registered",
    "supplier_invoice_paid",
    "supplier_invoice_cash_payment",
    "supplier_invoice_privately_paid",
    "supplier_credit_note",
  }
)

# A storno or a correction belongs to the entry it reverses or corrects (reverses_id, correction_of_id): an invoice
# verifikat's correction is the register's bookkeeping, a manual verifikat's storno is not. The source-type lists leave
# these two out and the root decides.
FOLLOWS_ITS_ORIGINAL = frozenset({"storno", "correction"})

# How far a correction of a correction is followed back.
MAX_ROOT_DEPTH = 4

type Side = Literal["receivables", "payables"]


@dataclass(frozen=True, slots=True)
class ReskontraSource:
  period: MeasureFiscalPeriod
  accounts: list[str]
  register_total: Decimal
  ledger_balance: Decimal
  pre_register_in_period: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class SideSpec:
  side: Side
  roles: tuple[AccountRole, ...]
  # The ledger's normal balance as a sign on debit minus credit: receivables are debit (1), payables credit (-1).
  sign: int
  register_source: CheckSource
  ledger_source: CheckSource
  cash_method: CheckRefusal
  engine_source_types: frozenset[str]


AR = SideSpec(
  side="receivables",
  roles=("accounts_receivable", "rot_rut_receivable"),
  sign=1,
  register_source={
    "report": "Kundreskontra (öppna kundfakturor)",
    "v1_path": "/reports/ar-ledger",
    "mcp_tool": "gnubok_get_ar_ledger",
    "screen": "/reports/kundreskontra",
  },
  ledger_source={
    "report": "Huvudbok, kundfordringskontona (BAS 1510 och 1513), hela räkenskapsåret",
    "v1_path": "/reports/general-ledger",
    "mcp_tool": "gnubok_get_general_ledger",
    "screen": "/reports/huvudbok",
  },
  cash_method={
    "code": "CASH_METHOD",
    "message_sv": "Bolaget använder kontantmetoden: obetalda kundfakturor bokförs först i bokslutet, så kundreskontran stäms av mot kundfordringarna först då.",
    "message_en": "The company uses the cash method: unpaid customer invoices are booked only at the year-end closing, so the customer ledger is reconciled against receivables only then.",
  },
  engine_source_types=frozenset(INVOICE_ENGINE_SOURCE_TYPES) - FOLLOWS_ITS_ORIGINAL,
)

AP = SideSpec(
  side="payables",
  roles=("accounts_payable",),
  sign=-1,
  register_source={
    "report": "Leverantörsreskontra (öppna leverantörsfakturor)",
    "v1_path": "/reports/supplier-ledger",
    "mcp_tool": "gnubok_get_supplier_ledger",
    "screen": "/reports/supplier-ledger",
  },
  ledger_source={
    "report": "Huvudbok, leverantörsskuldkontot (BAS 2440), hela räkenskapsåret",
    "v1_path": "/reports/general-ledger",
    "mcp_tool": "gnubok_get_general_ledger",
    "screen": "/reports/huvudbok",
  },
  cash_method={
    "code": "CASH_METHOD",
    "message_sv": "Bolaget använder kontantmetoden: obetalda leverantörsfakturor bokförs först i bokslutet, så leverantörsreskontran stäms av mot leverantörsskulderna först då.",
    "message_en": "The company uses the cash method: unpaid supplier invoices are booked only at the year-end closing, so the supplier ledger is reconciled against payables only then.",
  },
  engine_source_types=SUPPLIER_INVOICE_ENGINE_SOURCE_TYPES,
)


def _fx_missing(spec: SideSpec, count: int, difference: Decimal) -> CheckRefusal:
  sv = "kundfakturor" if spec.side == "receivables" else "leverantörsfakturor"
  en = "customer invoices" if spec.side == "receivables" else "supplier invoices"
  return {
    "code": "FX_RATE_MISSING",
    "message_sv": f"{count} {sv} i utländsk valuta saknar valutakurs, så reskontrans summa är ofullständig och avstämningen kan inte slutföras. Sätt kursen på fakturorna.",
    "message_en": f"{count} foreign-currency {en} have no exchange rate, so the register total is incomplete and the reconciliation cannot be completed. Set the rate on those invoices.",
    "details": {"unconverted_fx_count": count, "partial_difference": difference},
  }


def _sides_of(spec: SideSpec, register_total: Decimal, ledger_balance: Decimal) -> list[CheckSide]:
  is_ar = spec.side == "receivables"
  return [
    {
      "key": "register",
      "label_sv": f"Öppna {'kundfakturor' if is_ar else 'leverantörsfakturor'} i reskontran",
      "label_en": "Open customer invoices in the register" if is_ar else "Open supplier invoices in the register",
      "amount": register_total,
      "source": spec.register_source,
    },
    {
      "key": "ledger",
      "label_sv": "Bokförda kundfordringar" if is_ar else "Bokförda leverantörsskulder",
      "label_en": "Booked receivables" if is_ar else "Booked payables",
      "amount": ledger_balance,
      "source": spec.ledger_source,
    },
  ]


async def _run_side(ctx: CheckContext, spec: SideSpec, check_id: str) -> list[CheckRun[ReskontraSource]]:
  is_ar = spec.side == "receivables"
  try:
    async with ctx.session.begin_nested():
      return [await _compare(ctx, spec)]
  except Exception as err:
    report = "Kundreskontrans avstämning" if is_ar else "Leverantörsreskontrans avstämning"
    return [cannot_check({"kind": "company"}, ctx.today, source_failed(check_id, report, err))]


async def _compare(ctx: CheckContext, spec: SideSpec) -> CheckRun[ReskontraSource]:
  subject: CheckSubject = {"kind": "company"}
  as_of = ctx.today
  is_ar = spec.side == "receivables"
  facts = await company_facts(ctx)
  if facts.accounting_method == "cash":
    return cannot_check(subject, as_of, spec.cash_method)
  accounts, role_refusal = role_accounts(facts, spec.roles)
  if accounts is None:
    assert role_refusal is not None
    return cannot_check(subject, as_of, role_refusal)
  period = await fiscal_period_containing(ctx.session, ctx.company_id, as_of)
  if period is None:
    return cannot_check(subject, as_of, no_fiscal_period(as_of))

  pre_register_in_period = False
  if is_ar:
    card = await reports.generate_ar_reconciliation(ctx.session, ctx.company_id, period["id"])
    register_total, ledger_balance = card["ar_ledger_total"], card["account_1510_balance"]
    pre_register_in_period = card.get("pre_register_ar_in_period") is True
  else:
    card = await reports.generate_supplier_reconciliation(ctx.session, ctx.company_id, period["id"])
    register_total, ledger_balance = card["supplier_ledger_total"], card["account_2440_balance"]
  difference = round_ore(card["difference"])
  sides = _sides_of(spec, register_total, ledger_balance)
  if card["unconverted_fx_count"] > 0:
    return cannot_check(subject, as_of, _fx_missing(spec, card["unconverted_fx_count"], difference), sides)

  status = status_for(difference, TOLERANCE)
  what = "Kundreskontran" if is_ar else "Leverantörsreskontran"
  account = "kundfordringarna" if is_ar else "leverantörsskulderna"
  return {
    "subject": subject,
    "status": status,
    "difference": difference,
    "as_of": as_of,
    "summary_sv": f"{what} stämmer mot de bokförda {account}."
    if status == "ok"
    else f"{what} visar {kronor(register_total)} men de bokförda {account} är {kronor(ledger_balance)}: differens {kronor(difference)}.",
    "sides": sides,
    "refusal": None,
    "facts": {"fiscal_period_id": period["id"], **({"pre_register_invoices_in_period": True} if pre_register_in_period else {})},
    "source": ReskontraSource(period, accounts, register_total, ledger_balance, pre_register_in_period),
  }


async def _ids(ctx: CheckContext, sql: str, ids: Collection[str]) -> set[str]:
  """The one text column (`id`) of a read over the company's rows naming one of `ids`."""
  return {row["id"] for row in await db.rows(ctx.session, sql, {"c": ctx.company_id, "ids": list(ids)})}


async def _referenced_entry_ids(ctx: CheckContext, side: Side, entry_ids: Collection[str]) -> set[str]:
  """referencedEntryIds: the ids of `entry_ids` that an invoice, a supplier invoice or a payment of either references."""
  if not entry_ids:
    return set()
  references = (
    [("invoices", "journal_entry_id"), ("invoice_payments", "journal_entry_id")]
    if side == "receivables"
    else [
      ("supplier_invoices", "registration_journal_entry_id"),
      ("supplier_invoices", "payment_journal_entry_id"),
      ("supplier_invoice_payments", "journal_entry_id"),
    ]
  )
  union = " UNION ".join(
    f"SELECT {column} AS id FROM {table} WHERE company_id = CAST(:c AS uuid) AND {column} = ANY(CAST(:ids AS uuid[]))" for table, column in references
  )
  return await _ids(ctx, union, entry_ids)


async def _register_without_voucher(ctx: CheckContext, side: Side) -> list[CheckItem]:
  """registerWithoutVoucher: open register invoices (from the reskontra report) that no verifikat booked."""
  open_: list[tuple[str, CheckItem]] = []
  if side == "receivables":
    ledger = await ledgers.generate_ar_ledger(ctx.session, ctx.company_id, strict=True)
    for entry in ledger["entries"]:
      for invoice in entry["invoices"]:
        if invoice["outstanding"] == 0 or invoice["outstanding_sek"] is None:
          continue
        invoice_id = str(invoice["invoice_id"])
        open_.append(
          (
            invoice_id,
            {
              "part": "register_without_voucher",
              "item_type": "invoice",
              "invoice_id": invoice_id,
              "handle": to_handle("invoice", invoice_id),
              "date": invoice["invoice_date"] or None,
              "label": f"Faktura {invoice['invoice_number'] or 'utan nummer'}, {entry['customer_name']}",
              "amount": round_ore(invoice["outstanding_sek"]),
              "currency": invoice["currency"],
            },
          )
        )
    booked_sql = "SELECT id FROM invoices WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND journal_entry_id IS NOT NULL"
  else:
    ledger = await ledgers.generate_supplier_ledger(ctx.session, ctx.company_id, strict=True, include_invoices=True)
    for entry in ledger["entries"]:
      for invoice in entry.get("invoices") or []:
        if invoice["outstanding"] == 0:
          continue
        invoice_id = str(invoice["supplier_invoice_id"])
        number = invoice["supplier_invoice_number"]
        if number is None:
          number = f"ankomst {invoice['arrival_number']}" if invoice["arrival_number"] is not None else "utan nummer"
        open_.append(
          (
            invoice_id,
            {
              "part": "register_without_voucher",
              "item_type": "supplier_invoice",
              "supplier_invoice_id": invoice_id,
              "handle": to_handle("supplier_invoice", invoice_id),
              "date": invoice["invoice_date"] or None,
              "label": f"Leverantörsfaktura {number}, {entry['supplier_name']}",
              "amount": round_ore(invoice["outstanding_sek"]),
              "currency": invoice["currency"],
            },
          )
        )
    booked_sql = (
      "SELECT id FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND registration_journal_entry_id IS NOT NULL"
    )
  if not open_:
    return []
  booked = await _ids(ctx, booked_sql, [invoice_id for invoice_id, _ in open_])
  return [item for invoice_id, item in open_ if invoice_id not in booked]


@dataclass(frozen=True, slots=True)
class _EntryRoot:
  # The entry a storno or correction chain starts from; the entry itself otherwise.
  root_id: str
  root_source: str


async def _entry_roots(ctx: CheckContext, entries: Mapping[str, str]) -> dict[str, _EntryRoot]:
  """entryRoots: a storno or correction is followed back to the entry it reverses or corrects, up to MAX_ROOT_DEPTH
  links. An entry whose chain cannot be read to the end keeps the last entry read as its root."""
  heads: dict[str, tuple[str, str | None]] = {}
  pending = list(entries)
  for _depth in range(MAX_ROOT_DEPTH + 1):
    if not pending:
      break
    following: dict[str, None] = {}
    for row in await db.rows(
      ctx.session,
      "SELECT id, source_type, reverses_id, correction_of_id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
      {"c": ctx.company_id, "ids": pending},
    ):
      source = row["source_type"] or ""
      parent = (row["reverses_id"] or row["correction_of_id"]) if source in FOLLOWS_ITS_ORIGINAL else None
      heads[row["id"]] = (source, parent)
      if parent and parent not in heads:
        following[parent] = None
    pending = list(following)
  roots: dict[str, _EntryRoot] = {}
  for entry_id, source in entries.items():
    root_id = entry_id
    root_source = heads[entry_id][0] if entry_id in heads else source
    for _depth in range(MAX_ROOT_DEPTH):
      parent = heads[root_id][1] if root_id in heads else None
      if not parent or parent not in heads:
        break
      root_id = parent
      root_source = heads[parent][0]
    roots[entry_id] = _EntryRoot(root_id, root_source)
  return roots


async def _ledger_without_invoice(ctx: CheckContext, spec: SideSpec, source: ReskontraSource) -> tuple[list[CheckItem], Decimal]:
  """ledgerWithoutInvoice: (items, opening). Lines on the control accounts this fiscal year (the huvudbok generator,
  opening balance excluded) whose verifikat the invoice engine did not write and that no invoice or payment references,
  a storno or correction judged by the entry it reverses or corrects. Signed as they move the difference: the ledger is
  subtracted, so a receivables debit counts negative and a payables credit counts negative."""
  accounts = sorted(source.accounts)
  gl = await general_ledger.generate_general_ledger(ctx.session, ctx.company_id, source.period["id"], accounts[0], accounts[-1])
  opening = Decimal(0)
  candidates: list[tuple[str, CheckItem]] = []
  candidate_sources: dict[str, str] = {}
  for account in gl["accounts"]:
    if account["account_number"] not in accounts:
      continue
    opening += spec.sign * account["opening_balance"]
    for line in account["lines"]:
      if line["source_type"] in spec.engine_source_types:
        continue
      entry_id = str(line["journal_entry_id"])
      candidate_sources[entry_id] = line["source_type"]
      candidates.append(
        (
          entry_id,
          {
            "part": "ledger_without_invoice",
            "item_type": "journal_line",
            "journal_entry_id": entry_id,
            "account_number": account["account_number"],
            "handle": to_handle("journal_entry", entry_id),
            "date": line["date"],
            "label": f"{format_voucher(line)} {line['description']}".strip(),
            # The ledger side is subtracted from the register.
            "amount": round_ore(-spec.sign * (line["debit"] - line["credit"])),
          },
        )
      )
  followed = {entry_id: type_ for entry_id, type_ in candidate_sources.items() if type_ in FOLLOWS_ITS_ORIGINAL}
  roots = await _entry_roots(ctx, followed) if followed else {}
  referenced = await _referenced_entry_ids(ctx, spec.side, {*candidate_sources, *(root.root_id for root in roots.values())})

  def belongs_to_no_invoice(entry_id: str) -> bool:
    root = roots.get(entry_id) or _EntryRoot(entry_id, candidate_sources[entry_id])
    return root.root_source not in spec.engine_source_types and entry_id not in referenced and root.root_id not in referenced

  return [item for entry_id, item in candidates if belongs_to_no_invoice(entry_id)], round_ore(opening)


def _part(key: str, label_sv: str, label_en: str, items: Sequence[CheckItem]) -> CheckPart:
  return {"key": key, "label_sv": label_sv, "label_en": label_en, "amount": sum_ore(i["amount"] for i in items), "count": len(items)}


async def _explain_side(ctx: CheckContext, spec: SideSpec, run: CheckRun[ReskontraSource]) -> CheckBreakdown:
  source, difference = run["source"], run["difference"]
  if source is None or difference is None:
    return {"parts": [], "items": [], "residual": None, "reconciles": False}
  unbooked = await _register_without_voucher(ctx, spec.side)
  ledger_items, opening = await _ledger_without_invoice(ctx, spec, source)
  items = await sort_items(ctx, [*unbooked, *ledger_items])
  is_ar = spec.side == "receivables"
  parts = [
    _part(
      "register_without_voucher",
      "Öppna kundfakturor utan verifikat" if is_ar else "Öppna leverantörsfakturor utan verifikat",
      "Open customer invoices without a verifikat" if is_ar else "Open supplier invoices without a verifikat",
      unbooked,
    ),
    _part(
      "ledger_without_invoice",
      "Verifikat på kundfordringskontona utan faktura i reskontran" if is_ar else "Verifikat på leverantörsskuldkontot utan faktura i reskontran",
      "Vouchers on the receivables accounts without an invoice in the register"
      if is_ar
      else "Vouchers on the payables account without an invoice in the register",
      ledger_items,
    ),
  ]
  explained = sum_ore(p["amount"] for p in parts)
  residual = round_ore(difference - explained)
  reconciles = ties_out(explained, difference, len(items) + 1)
  notes: list[str] = []
  if not reconciles:
    notes.append(
      f"The two lists explain {js_amount(explained)} of {js_amount(difference)}. The residual is usually the part of the opening balance ({js_amount(opening)}) that has no invoice in the register, invoices whose payments in the register differ from their payment verifikat (marked paid without a verifikat, or a payment booked without marking the invoice), or rate differences on foreign-currency invoices."
    )
  if source.pre_register_in_period:
    notes.append(
      "Verifikat outside the invoice engine debit the receivables before the register's first invoice this fiscal year: invoice history exists only as journal entries."
    )
  breakdown: CheckBreakdown = {"parts": parts, "items": items, "residual": residual, "reconciles": reconciles}
  if notes:
    breakdown["note"] = " ".join(notes)
  return breakdown


async def _run_receivables(ctx: CheckContext) -> list[CheckRun[ReskontraSource]]:
  return await _run_side(ctx, AR, "receivables_vs_ledger")


async def _explain_receivables(ctx: CheckContext, run: CheckRun[ReskontraSource]) -> CheckBreakdown:
  return await _explain_side(ctx, AR, run)


async def _run_payables(ctx: CheckContext) -> list[CheckRun[ReskontraSource]]:
  return await _run_side(ctx, AP, "payables_vs_ledger")


async def _explain_payables(ctx: CheckContext, run: CheckRun[ReskontraSource]) -> CheckBreakdown:
  return await _explain_side(ctx, AP, run)


RECEIVABLES_VS_LEDGER: CheckDefinition[ReskontraSource] = CheckDefinition(
  id="receivables_vs_ledger",
  name_sv="Kundreskontran mot bokförda kundfordringar",
  name_en="Customer ledger against booked receivables",
  definition="Open customer invoices in the invoice register now (kundreskontra: outstanding amount in SEK at each invoice's rate, credit notes netted, ROT/RUT shares still owed by Skatteverket included) minus the booked balance of the receivables accounts (the accounts_receivable and rot_rut_receivable roles, BAS 1510 and 1513 in the Swedish pack) over the fiscal year that contains today, every posted entry of that year with its opening balance. Exactly the \"Avstämning mot 1510\" figure on the kundreskontra report. Zero means every open invoice is booked and nothing else sits on the accounts. Faktureringsmetoden only.",
  definition_sv="Öppna kundfakturor i fakturaregistret just nu (kundreskontran, utestående i kronor efter varje fakturas kurs, kreditfakturor nettade, ROT/RUT-andelar som Skatteverket ännu inte betalat inräknade) minus bokfört saldo på kundfordringskontona (BAS 1510 och 1513) för räkenskapsåret som omfattar dagens datum. Samma differens som avstämningen mot 1510 i kundreskontran. Noll betyder att varje öppen faktura är bokförd och att inget annat ligger på kontona. Bara faktureringsmetoden.",
  basis="Every balance sheet account is reconciled against its underlag: 1510 Kundfordringar against the kundreskontra (open invoices), Phase 1 of the bokslut (swedish-year-end-closing). Under kontantmetoden open invoices reach 1510 only through the bokslut entry (BFL 5 kap.), so the check does not run then.",
  unit="SEK",
  tolerance=TOLERANCE,
  subject_kind="company",
  compares=(AR.register_source, AR.ledger_source),
  next_action={
    "message_sv": "Öppna förklaringen: koppla fakturor utan verifikat till sitt verifikat, markera betalda fakturor som betalda, och rätta verifikat på 1510 som inte hör till någon faktura.",
    "tool": "gnubok_link_invoice_to_voucher",
    "screen": "/reports/kundreskontra",
  },
  run=_run_receivables,
  explain=_explain_receivables,
)

PAYABLES_VS_LEDGER: CheckDefinition[ReskontraSource] = CheckDefinition(
  id="payables_vs_ledger",
  name_sv="Leverantörsreskontran mot bokförda leverantörsskulder",
  name_en="Supplier ledger against booked payables",
  definition="Open supplier invoices in the supplier invoice register now (leverantörsreskontra: registered, approved, overdue and partly paid invoices, remaining amount in SEK at each invoice's rate) minus the booked balance (credit minus debit) of the payables account (the accounts_payable role, BAS 2440 in the Swedish pack) over the fiscal year that contains today, every posted entry of that year with its opening balance. Exactly the reconciliation figure on the leverantörsreskontra report. Zero means every open supplier invoice is booked and nothing else sits on the account. Faktureringsmetoden only.",
  definition_sv="Öppna leverantörsfakturor i registret just nu (leverantörsreskontran, återstående i kronor efter varje fakturas kurs) minus bokfört saldo (kredit minus debet) på leverantörsskuldkontot (BAS 2440) för räkenskapsåret som omfattar dagens datum. Samma differens som avstämningen i leverantörsreskontran. Noll betyder att varje öppen leverantörsfaktura är bokförd och att inget annat ligger på kontot. Bara faktureringsmetoden.",
  basis="Every balance sheet account is reconciled against its underlag: 2440 Leverantörsskulder against the leverantörsreskontra, Phase 1 of the bokslut (swedish-year-end-closing). Under kontantmetoden open supplier invoices reach 2440 only through the bokslut entry, so the check does not run then.",
  unit="SEK",
  tolerance=TOLERANCE,
  subject_kind="company",
  compares=(AP.register_source, AP.ledger_source),
  next_action={
    "message_sv": "Öppna förklaringen: koppla leverantörsfakturor utan verifikat till sitt verifikat och rätta verifikat på 2440 som inte hör till någon faktura.",
    "tool": "gnubok_link_supplier_invoice_to_voucher",
    "screen": "/reports/supplier-ledger",
  },
  run=_run_payables,
  explain=_explain_payables,
)
