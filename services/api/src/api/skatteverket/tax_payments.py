"""The payment of an AGI period's skatt + arbetsgivaravgifter to the skattekonto: its status and its payment file. Port of
src/app/api/skatteverket/tax-payments/[period]/route.ts and .../payment-file/route.ts."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.cash_accounts.nordea import NORDEA_AGREEMENT_ID_MISSING_SV, NORDEA_SIGNER_ID_MISSING_SV
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.invariants.org_number import org_number_key
from api.companies.entity_type import parse_entity_type
from api.companies.org_number import bank_file_id_org, read_company_org_number
from api.logging import Logger
from api.models.salary import AgiDeclaration
from api.money import round_ore
from api.payment_files.luhn import validate_bankgiro_number
from api.salary.payment.bg_lb_generator import generate_bankgiro_payment_bg_lb
from api.salary.payment.build_payment_file import node_buffer
from api.skatteverket.repository import TaxPaymentRepository
from api.skatteverket.skattekonto_ocr import SKATTEKONTO_BANKGIRO, resolve_skattekonto_ocr
from api.tax.agi_payable_declaration import read_agi_payment_period_conflict
from api.tax.deadline_config import get_agi_payment_due_date
from api.transactions.payments.bank_days import next_bank_day_iso, previous_bank_day_iso
from api.transactions.payments.batch_service import pays_through_swedbank_iso2, resolve_batch_debtor, supplier_pain001_debtor
from api.transactions.payments.order_skattekonto_day import (
  is_skattekonto_payment_signed,
  read_skattekonto_payments_towards,
  skattekonto_payment_pays_declaration,
)
from api.transactions.payments.order_skattekonto_sources import resolve_skattekonto_due_date
from api.transactions.payments.pain001_supplier import generate_supplier_pain001
from api.transactions.payments.paying_account import paying_account_missing_sv

type TaxPaymentFileFormat = Literal["bg_lb", "pain001"]

INVALID_PERIOD_SV = "Ogiltig period. Använd YYYY-MM (t.ex. 2026-04)."
_SWEDBANK_ISO2_SV = (
  "Swedbanks ISO 2.0-avtal betalar bara till bankkonton, och Skatteverket tar bara emot betalningar på bankgiro. Betala skatten i internetbanken."
)
_DEBTOR_MISSING_SV = {
  "iban": "Företagets IBAN saknas. Fyll i det under Inställningar → Fakturor för att skapa betalfil (ISO 20022).",
  "bic": "Företagsbankens BIC saknas och kunde inte härledas. Fyll i BIC under Inställningar → Fakturor för att skapa betalfilen.",
  "org_number": "Organisationsnummer saknas för företaget.",
  "swedbank_ids": "Swedbank kräver ditt SignerID och avtals-id (Corporate Pay) i betalfilen. Fyll i dem under Inställningar → Fakturor.",
  "nordea_signer_id": NORDEA_SIGNER_ID_MISSING_SV,
  "nordea_agreement_id": NORDEA_AGREEMENT_ID_MISSING_SV,
}


def parse_tax_period(period: str) -> tuple[int, int] | None:
  """A "YYYY-MM" period's (year, month), or None."""
  match = re.fullmatch(r"([0-9]{4})-([0-9]{2})", period)
  return (int(match[1]), int(match[2])) if match else None


def _now() -> datetime:
  return datetime.now(UTC)


# ── status ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def tax_payment_status(session: AsyncSession, company_id: UUID, log: Logger, period: str, year: int, month: int) -> dict[str, Any] | None:
  """The AGI declaration's payment-tracking fields (file generated at, paid at, totals), or None without a declaration, plus:

  `payment_due_date`: the day the period's tax and contributions must be on the skattekonto, from the deadline configuration
  (get_agi_payment_due_date: the 12th of the following month; the 17th when that month is January, or August up to the SEK 40M VAT taxable
  base; moved to a banking day).

  `period_conflict`: the refusal the payment file and the skattekonto payment give the declaration (AGI_PAYMENT_PERIOD_CONFLICT, crm#1768:
  it holds one run's totals while another live run is paid out in the month), so the panel says so instead of offering to pay it; None when
  it may be paid.

  `bank_payment`: see _bank_payment. None when there is none, when the period is marked paid or may not be paid, and when the payments cannot
  be read: it only informs, so a failed read never takes the panel down."""
  repository = TaxPaymentRepository(session, company_id)
  agi = await repository.agi_declaration(
    year,
    month,
    AgiDeclaration.total_tax,
    AgiDeclaration.total_avgifter,
    AgiDeclaration.tax_payment_file_generated_at,
    AgiDeclaration.tax_payment_file_format,
    AgiDeclaration.tax_paid_at,
    AgiDeclaration.status,
    AgiDeclaration.salary_run_id,
  )
  if agi is None:
    return None
  due_date = get_agi_payment_due_date(year, month, await repository.due_day_settings_or_default())

  declaration = {"status": agi.pop("status"), "salary_run_id": agi.pop("salary_run_id"), "period_year": year, "period_month": month}
  conflict = await read_agi_payment_period_conflict(session, company_id, declaration)
  period_conflict = conflict and {
    "code": conflict["code"],
    "message": conflict["messageSv"],
    "message_en": conflict["messageEn"],
    "details": conflict["details"],
  }

  bank_payment = None
  if not agi["tax_paid_at"] and not period_conflict and due_date:
    try:
      async with session.begin_nested():
        bank_payment = await _bank_payment(session, company_id, log, period, due_date, round_ore(agi["total_tax"] + agi["total_avgifter"]))
    except Exception as error:
      # Without it the panel offers Betala via banken as before, and the dialog still refuses a second payment on a day already in payment.
      log.warning("skattekonto bank payment read failed", error=error)
  return {**pg_row(agi), "payment_due_date": due_date, "period_conflict": period_conflict, "bank_payment": bank_payment}


async def _bank_payment(session: AsyncSession, company_id: UUID, log: Logger, period: str, due_date: str, declared: Decimal) -> dict[str, Any] | None:
  """A payment to the skattekonto through the bank made towards the period's due date: in payment (claimed for signing, signed or at the
  bank) or executed, from the banking day before it through the due date (read_skattekonto_payments_towards).

  The panel shows it, and offers no second payment when `pays_declaration` (skattekonto_payment_pays_declaration): it is signed or executed,
  and its amount is the declaration's to the öre, or the sum of everything declared due that day with it (resolve_skattekonto_due_date). One
  that reached the bank unsigned never executes, and any other larger amount may be the momsdeklaration due the same day alone: shown, with
  the button kept. A payment that pays it is the one shown, else one of the declaration's amount (its own payment, left unsigned), else the
  earliest. `signed` is the signing half of that rule for the payment shown: false, nothing pays it as it stands, and the panel names it Inte
  signerad instead of by its status, beside the button it keeps."""
  orders = await read_skattekonto_payments_towards(session, company_id, due_date)
  if not orders:
    return None
  now = _now()

  def pays(order: Mapping[str, Any], amount: Decimal) -> bool:
    return skattekonto_payment_pays_declaration(order, amount, now)

  paying = next((order for order in orders if pays(order, declared)), None)
  # A larger signed payment pays it only as the sum of everything declared due that day with this AGI in it (Betala allt som förfaller, or the
  # AGI added to the day's open moms payment); any other amount may be another declaration's alone.
  if paying is None and any(is_skattekonto_payment_signed(order, now) and round_ore(order["amount"]) > declared for order in orders):
    try:
      async with session.begin_nested():
        day = await resolve_skattekonto_due_date(session, company_id, due_date, today_iso_stockholm())
      if day["ok"] and any(part["source"] == "agi" and part["period"] == period for part in day["combined"]["components"]):
        paying = next((order for order in orders if pays(order, day["combined"]["total"])), None)
    except Exception as error:
      log.warning("skattekonto due day read failed", error=error)
  # Nothing pays it: the declaration's own payment left unsigned is the one to sign again, not another declaration's payment of the days.
  shown = paying or next((order for order in orders if round_ore(order["amount"]) == declared), orders[0])
  return {
    "status": shown["status"],
    "amount": round_ore(shown["amount"]),
    "requested_execution_date": shown["requested_execution_date"],
    # The rule pays_declaration reads, at the same instant: a payment that pays it is always signed.
    "signed": is_skattekonto_payment_signed(shown, now),
    "pays_declaration": paying is not None,
  }


# ── payment file ────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TaxPaymentFile:
  content: bytes
  filename: str
  content_type: str


class TaxPaymentFileRefused(Exception):
  """No file: the user's message and the status it answers with."""

  def __init__(self, message: str, status_code: int = 400) -> None:
    super().__init__(message)
    self.message = message
    self.status_code = status_code


class TaxPaymentPeriodConflict(Exception):
  """No file pays an unfiled declaration that holds one run's totals of a month with several (AGI_PAYMENT_PERIOD_CONFLICT, crm#1768)."""

  status_code = 409

  def __init__(self, conflict: dict[str, Any]) -> None:
    super().__init__(conflict["messageSv"])
    self.conflict = conflict


def _is_whole(amount: Decimal) -> bool:
  return amount == amount.to_integral_value()


def _file_payment_date(due_date: str) -> str:
  """The banking day before the period's due day, so the money is booked on the skattekonto when the due day comes: the day Betala via banken
  picks for the same payment (order_prepare_skattekonto). A file made after that day leaves on the first banking day from today."""
  day_before_due = previous_bank_day_iso(due_date)
  today = today_iso_stockholm()
  return next_bank_day_iso(today) if day_before_due < today else day_before_due


async def build_tax_payment_file(session: AsyncSession, company_id: UUID, period: str, year: int, month: int, file_format: str) -> TaxPaymentFile:
  """The file paying the period's skatt + arbetsgivaravgifter to Skatteverket's Bankgiro 5050-1055 with the company's Skattekontot OCR:
  a Bankgirot LB-fil (bg_lb), or ISO 20022 pain.001 XML through the supplier-payment generator, whose Swedish giro dialect (BG payee + SCOR
  OCR) is exactly this payment. Stamps tax_payment_file_generated_at and _format on the declaration.

  Per BFL: the file is räkenskapsinformation linked to the salary journal entry, subject to 7-year retention.

  Raises TaxPaymentFileRefused and TaxPaymentPeriodConflict; nothing is stamped then."""
  repository = TaxPaymentRepository(session, company_id)
  agi = await repository.agi_declaration(
    year, month, AgiDeclaration.id, AgiDeclaration.status, AgiDeclaration.salary_run_id, AgiDeclaration.total_tax, AgiDeclaration.total_avgifter
  )
  if agi is None:
    raise TaxPaymentFileRefused(f"Ingen AGI för perioden {period}. Generera AGI först.", 404)

  # One run's totals while another live run is paid out in the month: the file would leave that run's skatt and avgifter unpaid. A failed read
  # refuses too (raised: the wrapper answers it).
  declaration = {"salary_run_id": agi["salary_run_id"], "status": agi["status"], "period_year": year, "period_month": month}
  if conflict := await read_agi_payment_period_conflict(session, company_id, declaration):
    raise TaxPaymentPeriodConflict(conflict)

  # Declarations generated since the whole-krona change store the declared amounts (what Skatteverket computes from the underlag and draws): pay
  # exactly those. Legacy öre-bearing rows predate that storage; their salary bookings credited 2731 with the öre, so keep paying öre-exact as
  # before: the öre lands as a small skattekonto överskott (the pre-existing equilibrium) instead of stranding on 2731 with no counterpart.
  tax, avgifter = agi["total_tax"], agi["total_avgifter"]
  amount = tax + avgifter if _is_whole(tax) and _is_whole(avgifter) else round_ore(tax + avgifter)
  if amount <= 0:
    raise TaxPaymentFileRefused(f"Inget belopp att betala för perioden {period}.")

  company = await repository.company()
  org_number = await read_company_org_number(session, company_id) if company else None
  if company is None or not org_number:
    raise TaxPaymentFileRefused("Organisationsnummer saknas för företaget.")

  # The reference is the company's twelve-digit identity plus a Luhn check digit (13 digits), not the ten-digit form: Skatteverket rejects the
  # short one. Skatteverket's own reported OCR wins when the skattekonto has been synced; the derived value is the fallback. The form picks the
  # prefix: a personnummer keeps its century where an organisationsnummer takes "16", and getting that wrong yields a Luhn-valid OCR for the
  # wrong taxpayer.
  try:
    ocr = await resolve_skattekonto_ocr(session, company_id, org_number, parse_entity_type(company["entity_type"]))
  except Exception as error:
    raise TaxPaymentFileRefused(get_error_message(error)) from error

  due_date = get_agi_payment_due_date(year, month, await repository.due_day_settings())
  if not due_date:
    raise TaxPaymentFileRefused(INVALID_PERIOD_SV)
  payment = {"ocr": ocr, "amount": amount, "payment_date": _file_payment_date(due_date)}

  if file_format == "pain001":
    file = await _pain001_file(session, company_id, period, bank_file_id_org(company["org_number"], org_number_key(org_number)), payment)
  else:
    file = _bg_lb_file(period, company["name"], await repository.bankgiro(), payment)

  try:
    async with session.begin_nested():
      await repository.stamp_payment_file(agi["id"], _now(), file_format)
  except SQLAlchemyError:
    # The TS never looked at the stamp's error: the file is handed out all the same.
    pass
  return file


async def _pain001_file(session: AsyncSession, company_id: UUID, period: str, id_org: str, payment: Mapping[str, Any]) -> TaxPaymentFile:
  # The paying company resolves exactly like a supplier payment batch: the paying account (the primary bank account, the one salaries are booked
  # on: paying_account) with its IBAN and BIC, plus the org number, with the company bankgiro riding along so the BG payee is debited
  # BGNR-to-BGNR where the bank's MIG demands it (Swedbank Validex rule 219).
  resolution = await resolve_batch_debtor(session, company_id)
  # A Swedbank company's file takes Swedbank's ISO 2.0 form, which pays to bank accounts only, and Skatteverket is paid on its bankgiro: no file
  # Swedbank would accept, with or without the ids saved (crm#1156).
  if pays_through_swedbank_iso2(resolution):
    raise TaxPaymentFileRefused(_SWEDBANK_ISO2_SV)
  if not resolution["ok"]:
    missing, account = resolution["missing"], resolution.get("account")
    named = missing in ("iban", "bic") and account
    raise TaxPaymentFileRefused(paying_account_missing_sv(missing, account) if named else _DEBTOR_MISSING_SV[missing])

  # Deterministic per period, like the salary pain.001 MsgId: re-downloads reuse the id, so bank-side duplicate detection (keyed on MsgId) still
  # catches the same period being uploaded twice. Short enough (24) that the generator's -P1 / -TX0001 suffixes never cut the period away: a
  # brand-prefixed id was 34 characters, so every month's EndToEndId came out the same, and Swedbank refuses an EndToEndId repeated within 90 days
  # (MIG 2.0 PmtId/EndToEndId).
  line = {
    "payee": {"type": "bankgiro", "bankgiro": re.sub(r"[^0-9]", "", SKATTEKONTO_BANKGIRO)},
    "payee_name": "Skatteverket",
    # Skatteverket's seat; the MIG demands a creditor town (rule 222).
    "payee_city": "Solna",
    "amount": payment["amount"],
    "payment_date": payment["payment_date"],
    "reference": {"type": "ocr", "value": payment["ocr"]},
  }
  options = {"message_id": f"SKATT-{period}-{id_org}", "created_at": _now()}
  try:
    xml = generate_supplier_pain001(supplier_pain001_debtor(resolution["debtor"]), [line], options)
  except Exception as error:
    raise TaxPaymentFileRefused(get_error_message(error)) from error
  return TaxPaymentFile(node_buffer(xml, "utf-8"), f"pain001_skatt_{period}.xml", "application/xml; charset=utf-8")


def _bg_lb_file(period: str, company_name: str, bankgiro: str | None, payment: Mapping[str, Any]) -> TaxPaymentFile:
  if not bankgiro:
    # Same wording as the salary LB route: the settings overview shows a registry bankgiro that this route does not read.
    raise TaxPaymentFileRefused("Företagets bankgironummer är inte ifyllt. Fyll i det under Inställningar → Fakturor för att skapa betalfilen.")
  if not validate_bankgiro_number(bankgiro):
    raise TaxPaymentFileRefused("Bankgironumret är ogiltigt (felaktig kontrollsiffra).")
  line = {"receiverBankgiro": SKATTEKONTO_BANKGIRO, "ocr": payment["ocr"], "amount": payment["amount"], "receiverName": "Skatteverket"}
  try:
    result = generate_bankgiro_payment_bg_lb(
      {"name": company_name, "senderBankgiro": bankgiro}, line, {"paymentDate": payment["payment_date"], "periodLabel": period}
    )
  except Exception as error:
    raise TaxPaymentFileRefused(get_error_message(error)) from error
  return TaxPaymentFile(node_buffer(result["content"], "latin1"), result["filename"], "text/plain; charset=iso-8859-1")
