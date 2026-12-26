"""src/lib/invoices/autogiro/import-report.ts: reading a report from Bankgirot into the company's Autogiro. The person
downloads it in its bank and uploads it here, as with the deposit specification.

- Betalningsspecifikation: each debit becomes debited, failed (stopped in the funds check) or stays sent (Bankgirot tries
  again); each refund marks its debit refunded. The deposits are returned as `settlement`, shaped like a BG Max deposit, for
  the caller to attach to the bank rows (api.sie.service.attach_bg_max_deposits): that is what settles the invoices, through
  the batch allocation the person confirms, exactly as for Bankgiro Inbetalningar. Nothing here books.
- Avvisade betalningar: each debit becomes rejected, with Bankgirot's reason.
- Medgivandeavisering and Utdrag ur Medgivanderegistret: mandates are created or change status, and a new payer is linked to
  the customer whose customer number is its payer number (or whose organisationsnummer it gave), when exactly one fits.
- Medgivanden via Internetbanken: the payers who signed in their internet bank. With the person's decisions it writes the
  answer file (approve or reject, TK04) for the bank; Bankgirot cancels a mandate nobody answers within 18 banking days (Bg
  Autogiro Användarmanual 3.5.1). The answer carries the payer's account and personnummer, so it is returned for download and
  never stored.

A preview (apply False) reads and matches only. Applying records the report and writes the changes, once: the same file again
is refused, except a payment specification, whose deposits are returned again for a bank row that synced since, and the
internet-bank file, which may be answered again.

The writers carry the INSERT/UPDATE policies of the autogiro tables, as autogiro_service.py's do.
"""

import hashlib
import re
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.org_number import org_number_key
from api.common.zod import js_trim
from api.invoices.autogiro_codes import PAYMENT_STATUS_CODES, REFUND_REASON_CODES
from api.invoices.autogiro_report_parsers import (
  AutogiroInternetBankMandate,
  AutogiroInternetBankReport,
  AutogiroMandateNoticeReport,
  AutogiroMandateRegister,
  AutogiroPaymentLine,
  AutogiroPaymentSpecification,
  AutogiroRejectedPaymentsReport,
  AutogiroReport,
  parse_autogiro_report,
)
from api.invoices.autogiro_rules import normalize_payer_number
from api.invoices.autogiro_service import Result, _all, _failure, _require_policy, load_autogiro_settings, payee_of
from api.invoices.autogiro_writer import AutogiroIdentity, InternetBankAnswer, autogiro_file, mandate_section
from api.invoices.insert_row import insert_returning, update_returning
from api.invoices.rows import select_one
from api.money import round_ore, to_double
from api.payment_files.service import format_bankgiro_number

type MandateStatus = Literal["pending", "active", "cancelled", "rejected"]

# The reports whose text is kept: the others carry payers' accounts and personnummer.
_STORED_KINDS = frozenset({"payment_specification", "rejected_payments"})
_READ_AGAIN_KINDS = frozenset({"payment_specification", "internet_bank_mandates"})


@dataclass(frozen=True, slots=True)
class _Input:
  company_id: UUID
  user_id: UUID
  apply: bool
  today: str
  decisions: Mapping[str, str]


def _same_bankgiro(from_file: str | None, settings: Mapping[str, Any]) -> bool:
  return bool(from_file) and re.sub(r"[^0-9]", "", from_file or "").lstrip("0") == settings["bankgiro"].lstrip("0")


def _bankgiros_of(report: AutogiroReport) -> list[str | None]:
  return [m.bankgiro for m in report.mandates] if isinstance(report, AutogiroMandateRegister) else [s.bankgiro for s in report.sections]


async def import_autogiro_report(
  session: AsyncSession,
  *,
  company_id: UUID,
  user_id: UUID,
  content: str,
  filename: str | None,
  apply: bool,
  today: str,
  decisions: Mapping[str, str] | None = None,
) -> Result:
  """importAutogiroReport: {ok: True, kind, applied, repeat, sealed, issues, debits, mandates, settlement (the deposits to
  attach), answer_file ({filename, content} or None), file_id} or {ok: False, code, details?}. `decisions` approve or reject
  the internet-bank mandates per payer number; absent payers are left pending."""
  if apply:
    await _require_policy(session, company_id)
  settings = await load_autogiro_settings(session, company_id)
  if settings is None:
    return _failure("AUTOGIRO_SETTINGS_MISSING")

  report, detection = parse_autogiro_report(content)
  if report is None:
    if detection is not None and detection.reason == "old_layout":
      return _failure("AUTOGIRO_REPORT_OLD_LAYOUT")
    return _failure("AUTOGIRO_REPORT_UNKNOWN", {"report": detection.content} if detection else None)
  foreign = [bankgiro for bankgiro in _bankgiros_of(report) if not _same_bankgiro(bankgiro, settings)]
  if foreign:
    return _failure("AUTOGIRO_REPORT_WRONG_BANKGIRO", {"bankgiro": foreign[0]})
  errors = [issue for issue in report.issues if issue["severity"] == "error"]
  if apply and errors:
    return _failure("AUTOGIRO_REPORT_HAS_ERRORS", {"issues": errors[:5]})

  file_hash = hashlib.sha256(content.encode()).hexdigest()
  seen = await select_one(
    session,
    "SELECT id FROM autogiro_files WHERE company_id = CAST(:c AS uuid) AND direction = 'from_bankgirot' AND file_hash = :hash",
    {"c": str(company_id), "hash": file_hash},
  )
  # A payment specification read before: its statuses are written, but its deposits attach as often as it takes (a bank row
  # that synced since). Any other report is read once; the internet-bank file may be answered again.
  if apply and seen and report.kind not in _READ_AGAIN_KINDS:
    return _failure("AUTOGIRO_REPORT_ALREADY_IMPORTED")

  outcome: dict[str, Any] = {
    "kind": report.kind,
    "applied": apply,
    "repeat": seen is not None,
    "sealed": report.sealed,
    "issues": report.issues,
    "debits": [],
    "mandates": [],
    "settlement": [],
    "answer_file": None,
    "file_id": None,
  }
  input_ = _Input(company_id, user_id, apply, today, decisions or {})
  match report:
    case AutogiroPaymentSpecification():
      await _read_payment_specification(session, input_, report, outcome, repeat=seen is not None)
    case AutogiroRejectedPaymentsReport():
      await _read_rejected_payments(session, input_, report, outcome)
    case AutogiroMandateNoticeReport() | AutogiroMandateRegister():
      await _read_mandate_report(session, input_, report, outcome)
    case AutogiroInternetBankReport():
      await _read_internet_bank_mandates(session, input_, settings, report, outcome)

  if apply:
    outcome["file_id"] = seen["id"] if seen else await _record_report(session, input_, content, filename, file_hash, outcome)
  return {"ok": True, **outcome}


async def _record_report(session: AsyncSession, input_: _Input, content: str, filename: str | None, file_hash: str, outcome: Mapping[str, Any]) -> str:
  kind, debits, mandates = outcome["kind"], outcome["debits"], outcome["mandates"]
  summary: dict[str, Any]
  if kind in _STORED_KINDS:
    summary = {o: sum(d["outcome"] == o for d in debits) for o in ("debited", "failed", "retry", "rejected", "refunded", "unknown")}
    summary["settled_amount"] = to_double(round_ore(sum((d["amount"] for d in outcome["settlement"]), Decimal(0))))
  else:
    summary = {
      "mandates": len(mandates),
      **{status: sum(m["status"] == status for m in mandates) for status in ("active", "pending", "cancelled", "rejected")},
      "linked": sum(m["linked"] for m in mandates),
    }
  row = await insert_returning(
    session,
    "autogiro_files",
    {
      "company_id": input_.company_id,
      "direction": "from_bankgirot",
      "kind": kind,
      "filename": filename,
      "file_hash": file_hash,
      "content": content if kind in _STORED_KINDS else None,
      "summary": summary,
      "created_by": input_.user_id,
    },
  )
  return str(row["id"])


# -- Debits --


class _DebitPool:
  """The company's debits that a report can speak of: sent, or debited (a refund). Each is used once."""

  def __init__(self, debits: list[dict[str, Any]]) -> None:
    self._debits = debits

  @classmethod
  async def load(cls, session: AsyncSession, company_id: UUID) -> "_DebitPool":
    return cls(
      await _all(
        session,
        """
          SELECT b.id, b.payer_number, b.reference, b.status, i.invoice_number, cu.name AS customer_name
            FROM autogiro_debits b LEFT JOIN invoices i ON i.id = b.invoice_id LEFT JOIN customers cu ON cu.id = i.customer_id
           WHERE b.company_id = CAST(:c AS uuid) AND b.status IN ('sent', 'debited') ORDER BY b.id
        """,
        {"c": str(company_id)},
      )
    )

  def take(self, payer_number: str | None, reference: str | None, statuses: Collection[str]) -> dict[str, Any] | None:
    """Our debit by payer number and reference (the invoice's OCR), in the given statuses."""
    payer = normalize_payer_number(payer_number)
    if not payer or not reference:
      return None
    wanted = js_trim(reference)
    for index, debit in enumerate(self._debits):
      if debit["status"] in statuses and debit["payer_number"] == payer and debit["reference"] == wanted:
        return self._debits.pop(index)
    return None


def _debit_line(
  debit: Mapping[str, Any] | None,
  outcome: str,
  *,
  payer_number: str | None,
  reference: str | None,
  amount: Decimal,
  date: str | None,
  status_text: str | None,
) -> dict[str, Any]:
  """debited/failed: the outcome written; retry: Bankgirot tries again; unknown: no debit of ours fits."""
  return {
    "payer_number": payer_number,
    "reference": reference,
    "amount": amount,
    "date": date,
    "outcome": outcome if debit else "unknown",
    "invoice_number": debit["invoice_number"] if debit else None,
    "status_text": status_text,
  }


async def _set_debit_status(session: AsyncSession, company_id: UUID, debit_id: str, status: str, status_text: str | None, status_date: str | None) -> None:
  values = {"status": status, "status_text": status_text, "status_date": status_date}
  await update_returning(session, "autogiro_debits", values, {"id": debit_id, "company_id": company_id}, "id")


def _payment(amount: Decimal, reference: str | None, payer_name: str | None) -> dict[str, Any]:
  """A payment of a deposit, in the shape the BG Max attachment takes."""
  return {
    "kind": "payment",
    "amount": amount,
    "payer_bankgiro": None,
    "reference": reference,
    # A reference we wrote ourselves: the invoice's OCR, checked when written.
    "reference_code": "2",
    "extra_references": [],
    "message": "Autogiro",
    "payer_name": payer_name,
    "payer_org_number": None,
    "bgc_serial": None,
  }


def _payment_outcome(line: AutogiroPaymentLine) -> tuple[str, str | None]:
  if line.completed:
    return "debited", None
  return "retry" if line.status == "9" else "failed", PAYMENT_STATUS_CODES.get(line.status) or f"Statuskod {line.status}"


async def _read_payment_specification(
  session: AsyncSession, input_: _Input, report: AutogiroPaymentSpecification, outcome: dict[str, Any], *, repeat: bool
) -> None:
  pool = await _DebitPool.load(session, input_.company_id)
  writes: list[tuple[str, str, str | None, str | None]] = []
  # Read before: the debits it speaks of are already debited, and nothing is written again.
  open_ = ("sent", "debited") if repeat else ("sent",)

  for section in report.sections:
    for deposit in section.deposits:
      payments: list[dict[str, Any]] = []
      for line in deposit.debits:
        debit = pool.take(line.payer_number, line.reference, open_)
        result, status_text = _payment_outcome(line)
        outcome["debits"].append(
          _debit_line(debit, result, payer_number=line.payer_number, reference=line.reference, amount=line.amount, date=line.date, status_text=status_text)
        )
        if debit:
          writes.append((debit["id"], "sent" if result == "retry" else result, status_text, line.date))
        if line.completed:
          payments.append(_payment(line.amount, line.reference, debit["customer_name"] if debit else None))
      if deposit.balanced and deposit.date and section.bankgiro and payments:
        outcome["settlement"].append(
          {
            "bankgiro": section.bankgiro,
            "bank_account": deposit.bank_account,
            "date": deposit.date,
            "serial": deposit.serial,
            "amount": deposit.amount,
            "currency": "SEK",
            "payments": payments,
          }
        )
    for refund in section.refunds:
      debit = pool.take(refund.payer_number, refund.original_reference, ("debited", "sent"))
      reason = REFUND_REASON_CODES.get(refund.reason_code) if refund.reason_code else None
      status_text = f"Återbetald till betalaren{f': {reason}' if reason else ''}"
      outcome["debits"].append(
        _debit_line(
          debit,
          "refunded",
          payer_number=refund.payer_number,
          reference=refund.original_reference,
          amount=refund.amount,
          date=refund.date,
          status_text=status_text,
        )
      )
      if debit:
        writes.append((debit["id"], "refunded", status_text, refund.date))
  if input_.apply and not repeat:
    for write in writes:
      await _set_debit_status(session, input_.company_id, *write)


async def _read_rejected_payments(session: AsyncSession, input_: _Input, report: AutogiroRejectedPaymentsReport, outcome: dict[str, Any]) -> None:
  pool = await _DebitPool.load(session, input_.company_id)
  for section in report.sections:
    for payment in section.payments:
      if payment.direction != "debit":
        continue
      debit = pool.take(payment.payer_number, payment.reference, ("sent",))
      status_text = payment.comment or (f"Kommentarskod {payment.comment_code}" if payment.comment_code else None)
      outcome["debits"].append(
        _debit_line(
          debit,
          "rejected",
          payer_number=payment.payer_number,
          reference=payment.reference,
          amount=payment.amount,
          date=payment.date,
          status_text=status_text,
        )
      )
      if debit and input_.apply:
        await _set_debit_status(session, input_.company_id, debit["id"], "rejected", status_text, section.written_on)


# -- Mandates --


@dataclass(slots=True)
class _CustomerKeys:
  names: dict[str, str] = field(default_factory=dict)
  by_payer_number: defaultdict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
  by_org_number: defaultdict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
  with_active: set[str] = field(default_factory=set)

  def customer_for(self, payer_number: str, identity_number: str | None) -> str | None:
    """The one customer a new payer belongs to: its customer number is the payer number, or its organisationsnummer the
    identity given."""
    by_number = self.by_payer_number.get(payer_number, [])
    if by_number:
      return by_number[0] if len(by_number) == 1 else None
    by_org = self.by_org_number.get(org_number_key(identity_number) or "", [])
    return by_org[0] if len(by_org) == 1 else None


@dataclass(frozen=True, slots=True)
class _MandateChange:
  payer_number: str
  payer_name: str | None
  identity_number: str | None
  status: MandateStatus | None
  status_text: str | None
  changed_on: str | None
  source: Literal["register", "notice", "internet_bank"]
  create_if_missing: bool
  """Create the mandate when it is not known yet (an active or pending one)."""


class _Mandates:
  """The company's mandates, by payer number, and the customers a new payer can be linked to."""

  def __init__(self, session: AsyncSession, input_: _Input, mandates: list[dict[str, Any]], keys: _CustomerKeys) -> None:
    self._session, self._input, self._keys = session, input_, keys
    self._by_payer = {m["payer_number"]: m for m in mandates}

  @classmethod
  async def load(cls, session: AsyncSession, input_: _Input) -> "_Mandates":
    params = {"c": str(input_.company_id)}
    mandates = await _all(
      session, "SELECT id, customer_id, payer_number, status, payer_name FROM autogiro_mandates WHERE company_id = CAST(:c AS uuid)", params
    )
    customers = await _all(
      session, "SELECT id, name, customer_number, org_number FROM customers WHERE company_id = CAST(:c AS uuid) AND archived_at IS NULL ORDER BY id", params
    )
    keys = _CustomerKeys()
    for customer in customers:
      keys.names[customer["id"]] = customer["name"]
      if payer_number := normalize_payer_number(customer["customer_number"]):
        keys.by_payer_number[payer_number].append(customer["id"])
      if org_key := org_number_key(customer["org_number"]):
        keys.by_org_number[org_key].append(customer["id"])
    keys.with_active = {m["customer_id"] for m in mandates if m["status"] == "active" and m["customer_id"]}
    return cls(session, input_, mandates, keys)

  def is_active(self, payer_number: str) -> bool:
    mandate = self._by_payer.get(payer_number)
    return mandate is not None and mandate["status"] == "active"

  async def change(self, change: _MandateChange) -> dict[str, Any]:
    """Applies one mandate change to the pool (and the database when applying), and reports it."""
    keys, existing = self._keys, self._by_payer.get(change.payer_number)
    customer_id: str | None = existing["customer_id"] if existing else None
    linked = False
    if not customer_id:
      candidate = keys.customer_for(change.payer_number, change.identity_number)
      # One active mandate per customer: a second payer for the same customer stays for the person to link.
      if candidate and not (change.status == "active" and candidate in keys.with_active):
        customer_id, linked = candidate, True
    line = {
      "payer_number": change.payer_number,
      "payer_name": change.payer_name,
      # The status the mandate gets (None: unchanged).
      "status": change.status,
      "previous_status": existing["status"] if existing else None,
      "customer_id": customer_id,
      "customer_name": keys.names.get(customer_id) if customer_id else None,
      # A customer was matched to a payer not linked before.
      "linked": linked,
      "status_text": change.status_text,
    }
    if not self._input.apply or (existing is None and not change.create_if_missing):
      return line

    values = {
      "status": change.status or (existing["status"] if existing else "pending"),
      "status_text": change.status_text,
      "status_changed_on": change.changed_on,
      "payer_name": change.payer_name if change.payer_name is not None or existing is None else existing["payer_name"],
      "customer_id": customer_id,
    }
    if existing:
      where = {"id": existing["id"], "company_id": self._input.company_id}
      await update_returning(self._session, "autogiro_mandates", values, where, "id")
      existing.update(status=values["status"], customer_id=customer_id)
    else:
      new = {"company_id": self._input.company_id, "payer_number": change.payer_number, "source": change.source, **values}
      row = await insert_returning(self._session, "autogiro_mandates", new)
      self._by_payer[change.payer_number] = {"id": row["id"], "payer_number": change.payer_number, **values}
    if change.status == "active" and customer_id:
      keys.with_active.add(customer_id)
    return line


def _notice_status(information_code: str | None, comment_code: str | None) -> MandateStatus | None:
  """What a mandate notice record does to the mandate (Bg Autogiro Teknisk manual 8.3.3)."""
  if information_code in ("03", "10", "43", "44", "46"):
    return "cancelled"
  if information_code in ("04", "42"):
    # 32 new mandate; 10 it is already in the register: either way it stands.
    return "active" if comment_code in ("32", "10") else "rejected"
  return None


async def _read_mandate_report(
  session: AsyncSession, input_: _Input, report: AutogiroMandateNoticeReport | AutogiroMandateRegister, outcome: dict[str, Any]
) -> None:
  mandates = await _Mandates.load(session, input_)
  changes: list[_MandateChange] = []
  if isinstance(report, AutogiroMandateNoticeReport):
    for notice in (n for section in report.sections for n in section.mandates):
      payer_number = normalize_payer_number(notice.payer_number)
      if not payer_number:
        continue
      status = _notice_status(notice.information_code, notice.comment_code)
      changes.append(
        _MandateChange(
          payer_number=payer_number,
          payer_name=None,
          identity_number=notice.identity_number,
          status=status,
          status_text=" ".join(t for t in (notice.information, notice.comment) if t) or None,
          changed_on=notice.action_date,
          source="notice",
          create_if_missing=status == "active",
        )
      )
  else:
    for record in report.mandates:
      payer_number = normalize_payer_number(record.payer_number)
      if not payer_number:
        continue
      approved = record.status == "approved"
      changes.append(
        _MandateChange(
          payer_number=payer_number,
          payer_name=None,
          identity_number=record.identity_number,
          status="active" if approved else "pending",
          status_text="Godkänt i Bankgirots medgivanderegister." if approved else "Under förfrågan hos Bankgirot.",
          changed_on=record.changed_on or record.created_on,
          source="register",
          create_if_missing=True,
        )
      )
  for change in changes:
    outcome["mandates"].append(await mandates.change(change))


def _internet_bank_change(record: AutogiroInternetBankMandate, payer_number: str, decided: str | None, already: bool, written_on: str | None) -> _MandateChange:
  status: MandateStatus | None = "pending"
  status_text: str | None = "Tecknat i internetbanken, väntar på svar (godkänn eller avvisa inom 18 bankdagar)."
  if already:
    status = status_text = None
  elif decided == "approve":
    status, status_text = "active", "Godkänt i Fortknox. Ladda upp svarsfilen i banken inom 18 bankdagar."
  elif decided == "reject":
    status, status_text = "rejected", "Avvisat i Fortknox. Ladda upp svarsfilen i banken."
  return _MandateChange(
    payer_number=payer_number,
    payer_name=record.name_and_address[0] if record.name_and_address else None,
    identity_number=record.identity_number,
    status=status,
    status_text=status_text,
    changed_on=written_on,
    source="internet_bank",
    create_if_missing=not already,
  )


async def _read_internet_bank_mandates(
  session: AsyncSession, input_: _Input, settings: Mapping[str, Any], report: AutogiroInternetBankReport, outcome: dict[str, Any]
) -> None:
  mandates = await _Mandates.load(session, input_)
  answers: list[InternetBankAnswer] = []

  def warn(line: int, message: str) -> None:
    outcome["issues"].append({"line": line, "severity": "warning", "message": message})

  for section in report.sections:
    for record in section.mandates:
      payer_number = normalize_payer_number(record.payer_number)
      if not payer_number:
        warn(record.line, "Betalaren angav inget giltigt betalarnummer. Avvisa medgivandet i Autogiro Online.")
        continue
      account, identity = record.bank_account, record.identity_number
      # The file carries what an answer needs: the account and the personnummer.
      answerable = account is not None and len(account.clearing) == 4 and identity is not None and len(identity) == 12
      decided = input_.decisions.get(payer_number)
      already = mandates.is_active(payer_number)
      line = await mandates.change(_internet_bank_change(record, payer_number, decided, already, section.written_on))
      # The decision applied, or the default the page offers; absent (undefined in the TS) for a mandate that already stands.
      if decision := decided or (None if already else "approve"):
        line["decision"] = decision
      line["answerable"] = answerable
      outcome["mandates"].append(line)

      if decided and account is not None and identity is not None and answerable:
        if not already:
          answers.append(InternetBankAnswer(payer_number, account, AutogiroIdentity("person", identity), decided == "approve"))
      elif decided:
        warn(
          record.line,
          f"Medgivandet för betalarnummer {payer_number} saknar konto eller personnummer i filen och kan inte besvaras här. Svara i Autogiro Online.",
        )

  if input_.apply and answers:
    outcome["answer_file"] = {
      "filename": f"autogiro-medgivandesvar-{input_.today}.txt",
      "content": autogiro_file([mandate_section(payee_of(settings), input_.today, answers)]),
    }


# -- Settling without a report --


async def deposits_from_own_debits(session: AsyncSession, company_id: UUID, today: str) -> Result:
  """depositsFromOwnDebits: the debits Fortknox wrote whose payment day has come, as one deposit per day: {deposits,
  debit_ids} (parallel lists), or {ok: False, code}. A day's deposit is what the bank row will be when every debit of that day
  went through (Bankgirot credits one deposit per payment day and bankgiro). For a company that reads Bankgirot's reports in
  Autogiro Online rather than on file. The BG Max attachment takes such a deposit only when a bank row has exactly its amount,
  so a day where one debit failed or moves to a retry waits for the report or the person."""
  settings = await load_autogiro_settings(session, company_id)
  if settings is None:
    return _failure("AUTOGIRO_SETTINGS_MISSING")
  debits = await _all(
    session,
    """
      SELECT b.id, CAST(b.amount AS text) AS amount, b.debit_date, b.reference, cu.name AS customer_name
        FROM autogiro_debits b LEFT JOIN invoices i ON i.id = b.invoice_id LEFT JOIN customers cu ON cu.id = i.customer_id
       WHERE b.company_id = CAST(:c AS uuid) AND b.status = 'sent' AND b.debit_date <= CAST(CAST(:today AS text) AS date)
       ORDER BY b.debit_date, b.id
    """,
    {"c": str(company_id), "today": today},
  )
  by_day: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
  for debit in debits:
    by_day[debit["debit_date"]].append(debit)
  deposits = [
    {
      "bankgiro": format_bankgiro_number(settings["bankgiro"]),
      "bank_account": None,
      "date": date,
      "serial": None,
      "amount": round_ore(sum((Decimal(d["amount"]) for d in day), Decimal(0))),
      "currency": "SEK",
      "payments": [_payment(Decimal(d["amount"]), d["reference"], d["customer_name"]) for d in day],
    }
    for date, day in by_day.items()
  ]
  return {"deposits": deposits, "debit_ids": [[d["id"] for d in day] for day in by_day.values()]}


async def mark_debits_debited(session: AsyncSession, company_id: UUID, debit_ids: Sequence[str], date: str) -> None:
  """The debits of a day whose deposit was found on the bank account: debited, as the bank shows."""
  if not debit_ids:
    return
  await _require_policy(session, company_id)
  await session.execute(
    text("""
      UPDATE autogiro_debits
         SET status = 'debited', status_date = CAST(CAST(:date AS text) AS date), status_text = 'Insättningen finns på bankkontot med exakt dagens summa.'
       WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid) AND status = 'sent'
    """),
    {"date": date, "ids": list(debit_ids), "c": str(company_id)},
  )
