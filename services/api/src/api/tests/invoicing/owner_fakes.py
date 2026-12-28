"""TS behavior of the vat module's country helpers (src/lib/vat/country-codes.ts) that invoicing reaches while they
are PortStubs in api.vat.service. Built on the parties fakes of the same table."""

import re
from datetime import UTC, datetime
from typing import Any

from api.bookkeeping.rows import pg_row
from api.cash_accounts.ledger_slots import normalize_iban
from api.parties.rpc import RpcError
from api.tests.banking.payments_fakes import validate_plusgiro_number
from api.tests.ledger.owner_fakes import default_rate_for_vat_treatment
from api.tests.parties import owner_fakes as parties_fakes
from api.tests.tenancy.owner_fakes import is_valid_swedish_vat_number, luhn_check_digit, luhn_validate, normalize_vat_number, validate_bankgiro_number
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ASSIGNED_COUNTRY_CODES = frozenset(
  (
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ "
    + "CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR "
    + "GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP "
    + "KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT "
    + "MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW "
    + "SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ "
    + "UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW XI XK"
  ).split(" ")
)

normalize_country_code = parties_fakes.normalize_country_code
is_eu_trade_vat_prefix = parties_fakes._is_eu_trade_vat_prefix
vat_number_country_prefix = parties_fakes._vat_number_country_prefix


def is_assigned_country_code(code: str | None) -> bool:
  return isinstance(code, str) and code in ASSIGNED_COUNTRY_CODES


def country_permits_reverse_charge(country: str | None) -> bool:
  return normalize_country_code(country) != "SE"


def is_eu_goods_destination(code: str) -> bool:
  return parties_fakes._is_eu_vat_area_country(code) or code == "XI"


_COUNTRY_NAMES = {code: (name, name_en) for code, name, name_en, *_ in [*parties_fakes.EU_COUNTRIES, *parties_fakes.NON_EU_COUNTRIES]}


def get_country_name(code: str | None, locale: str = "sv") -> str:
  if not code:
    return ""
  normalized = normalize_country_code(code)
  names = _COUNTRY_NAMES.get(normalized) if normalized else None
  if names is None:
    return normalized if normalized is not None else code
  return names[1] if locale == "en" else names[0]


# ACCOUNT_VAT_TREATMENTS (src/lib/vat/account-vat-treatment.ts)
ACCOUNT_VAT_TREATMENTS = frozenset(
  (
    "standard_25",
    "reduced_12",
    "reduced_6",
    "exempt",
    "reverse_charge_domestic",
    "reverse_charge_eu_goods",
    "reverse_charge_eu_services",
    "reverse_charge_non_eu_services",
    "export_goods",
    "export_services",
    "vmb",
    "rental_voluntary",
    "oss",
    "triangulation_eu_goods",
    "own_use",
    "import_goods",
  )
)


def is_account_vat_treatment(value: Any) -> bool:
  return isinstance(value, str) and value in ACCOUNT_VAT_TREATMENTS


FAKES = {
  "default_rate_for_vat_treatment": default_rate_for_vat_treatment,
  "is_account_vat_treatment": is_account_vat_treatment,
  "is_valid_swedish_vat_number": is_valid_swedish_vat_number,
  "normalize_vat_number": normalize_vat_number,
  "get_country_name": get_country_name,
  "normalize_country_code": normalize_country_code,
  "is_assigned_country_code": is_assigned_country_code,
  "country_permits_reverse_charge": country_permits_reverse_charge,
  "is_eu_goods_destination": is_eu_goods_destination,
  "is_eu_vat_area_country": parties_fakes._is_eu_vat_area_country,
  "is_eu_trade_vat_prefix": is_eu_trade_vat_prefix,
  "vat_number_country_prefix": vat_number_country_prefix,
}


# ── reports' src/lib/reports/vat-revenue-accounts.ts (api.reports.vat_revenue_accounts stub) ─────────────────────────

_NOT_DOMESTIC_SALE = re.compile(
  r"momsfri|utan moms|\bej moms|undantag|momsbefri|omvänd|\bvmb\b|vinstmarginal|export|utanför|eu-land|unionsintern|\boss\b|(?<![\d,.])\b0\s*%",
  re.IGNORECASE,
)


def _infer_domestic_sales_rate(account_number: str, account_name: str) -> float | None:
  match = re.fullmatch(r"30[0-9]([123])", account_number)
  if match is None or _NOT_DOMESTIC_SALE.search(account_name):
    return None
  expected = {"1": 0.25, "2": 0.12, "3": 0.06}[match[1]]
  named = {int(m) / 100 for m in re.findall(r"\b(25|12|6)\s*%\s*moms\b", account_name, re.IGNORECASE)}
  return expected if named == {expected} else None


def resolve_effective_vat_rate(row: Any) -> float | None:
  account_class = row.get("account_class")
  if account_class is None:
    account_class = int(row["account_number"][0])
  configured = None if row["default_vat_rate"] is None else float(row["default_vat_rate"])
  if configured is not None:
    return configured
  if is_account_vat_treatment(row["default_vat_treatment"]):
    return default_rate_for_vat_treatment(row["default_vat_treatment"], account_class)
  return _infer_domestic_sales_rate(row["account_number"], row["account_name"]) if account_class == 3 else None


REPORTS_FAKES = {"resolve_effective_vat_rate": resolve_effective_vat_rate}


# ── salary/personnummer-format.ts ────────────────────────────────────────────────────────────────────────────────


def _luhn_validate(number: str) -> bool:
  if len(number) < 2:
    return False
  total = 0
  for i, ch in enumerate(reversed(number[:-1])):
    d = int(ch) * (2 if i % 2 == 0 else 1)
    total += d - 9 if d > 9 else d
  return (10 - total % 10) % 10 == int(number[-1])


def validate_personnummer(personnummer: str) -> dict[str, Any]:
  digits = re.sub(r"\D", "", personnummer)
  if len(digits) != 12:
    return {"valid": False, "error": "Personnummer måste vara 12 siffror (ÅÅÅÅMMDDNNNN)"}
  year, month, day = int(digits[:4]), int(digits[4:6]), int(digits[6:8])
  if year < 1900 or year > 2100:
    return {"valid": False, "error": "Ogiltigt år"}
  if month < 1 or month > 12:
    return {"valid": False, "error": "Ogiltig månad"}
  birth_day = day - 60 if day > 60 else day
  if birth_day < 1 or birth_day > 31:
    return {"valid": False, "error": "Ogiltig dag"}
  if not _luhn_validate(digits[2:]):
    return {"valid": False, "error": "Ogiltigt kontrollnummer (Luhn)"}
  return {"valid": True}


def expand_personnummer_to12(value: str, now: Any = None) -> str | None:
  now = now or datetime.now(UTC)
  trimmed = value.strip()
  digits = re.sub(r"\D", "", trimmed)
  if len(digits) == 12:
    return digits
  if len(digits) != 10:
    return None
  yy, month, day = int(digits[:2]), int(digits[2:4]), int(digits[4:6])
  birth_day = day - 60 if day > 60 else day
  today = now.year * 10000 + now.month * 100 + now.day
  year = (now.year // 100) * 100 + yy
  if year * 10000 + month * 100 + birth_day > today:
    year -= 100
  if "+" in trimmed:
    year -= 100
  return f"{year}{digits[2:]}"


def extract_last4(personnummer: str) -> str:
  return re.sub(r"\D", "", personnummer)[-4:]


SALARY_FAKES = {
  "validate_personnummer": validate_personnummer,
  "expand_personnummer_to12": expand_personnummer_to12,
  "extract_last4": extract_last4,
}


# ── purchasing's src/lib/bankgiro/luhn.ts (api.payment_files.service stubs) ───────────────────────────────────────


def generate_ocr_reference(invoice_number: str) -> str:
  digits = re.sub(r"\D", "", invoice_number)
  if len(digits) == 0 or len(digits) > 24:
    return invoice_number
  return digits + str(luhn_check_digit(digits))


def generate_length_digit_ocr_reference(invoice_number: str) -> str | None:
  digits = re.sub(r"\D", "", invoice_number)
  if len(digits) == 0 or len(digits) > 23:
    return None
  payload = digits + str((len(digits) + 2) % 10)
  return payload + str(luhn_check_digit(payload))


def validate_ocr_reference(ocr: str) -> bool:
  if not re.fullmatch(r"[0-9]+", ocr):
    return False
  if len(ocr) < 2 or len(ocr) > 25:
    return False
  return luhn_validate(ocr)


def format_bankgiro_number(value: str) -> str:
  digits = re.sub(r"[-\s]", "", value)
  if len(digits) == 7:
    return digits[:3] + "-" + digits[3:]
  if len(digits) == 8:
    return digits[:4] + "-" + digits[4:]
  return value


def format_plusgiro_number(value: str) -> str:
  digits = re.sub(r"[-\s]", "", value)
  if len(digits) < 2 or len(digits) > 8:
    return value
  return digits[:-1] + "-" + digits[-1:]


# ── public_api's src/lib/api/v1/check-period-lock.ts (api.public_v1.service stub) ─────────────────────────────────


async def check_period_lock(session: AsyncSession, company_id: Any, date: str) -> dict[str, Any]:
  lock_through = (
    await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
  ).scalar_one_or_none()
  if lock_through and date <= str(lock_through):
    return {"locked": True, "reason": "company_lock_date_covers"}
  period = (
    (
      await session.execute(
        text("""
          SELECT id, is_closed, locked_at FROM fiscal_periods
          WHERE company_id = CAST(:c AS uuid) AND period_start <= CAST(CAST(:d AS text) AS date) AND period_end >= CAST(CAST(:d AS text) AS date)
        """),
        {"c": str(company_id), "d": date},
      )
    )
    .mappings()
    .first()
  )
  if period is None:
    return {"locked": False, "reason": "no_fiscal_period"}
  if period["is_closed"]:
    return {"locked": True, "reason": "period_is_closed", "fiscal_period_id": str(period["id"])}
  if period["locked_at"]:
    return {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": str(period["id"])}
  return {"locked": False, "fiscal_period_id": str(period["id"])}


PUBLIC_V1_FAKES = {"check_period_lock": check_period_lock}


LUHN_FAKES = {
  "format_bankgiro_number": format_bankgiro_number,
  "format_plusgiro_number": format_plusgiro_number,
  "generate_ocr_reference": generate_ocr_reference,
  "generate_length_digit_ocr_reference": generate_length_digit_ocr_reference,
  "validate_ocr_reference": validate_ocr_reference,
  "luhn_validate": luhn_validate,
  "validate_bankgiro_number": validate_bankgiro_number,
  "validate_plusgiro_number": validate_plusgiro_number,
}


# ── purchasing's src/lib/supplier-invoices/payment-details-backfill.ts (api.supplier_invoices.service stubs) ─────────


def is_valid_iban(raw: str | None) -> bool:
  iban = normalize_iban(raw)
  if not iban or not re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", iban):
    return False
  remainder = 0
  for ch in iban[4:] + iban[:4]:
    for digit in str(ord(ch) - 55) if ch >= "A" else ch:
      remainder = (remainder * 10 + int(digit)) % 97
  return remainder == 1


def is_valid_bic(raw: str | None) -> bool:
  bic = re.sub(r"\s+", "", raw or "").upper()
  return re.fullmatch(r"[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?", bic) is not None


PURCHASING_FAKES = {"is_valid_iban": is_valid_iban, "is_valid_bic": is_valid_bic}


# ── peppol's stage_peppol_delivery_as_actor RPC (api.peppol.service stub), its SQL body run as statements ─────────────


async def stage_peppol_delivery_as_actor(
  session: AsyncSession,
  *,
  actor_id: Any,
  company_id: Any,
  invoice_id: str,
  recipient_scheme: str,
  recipient_identifier: str,
  customization_id: str,
  profile_id: str,
  filename: str,
  xml_payload: str,
  xml_sha256: str,
) -> dict[str, Any]:
  params = {"a": str(actor_id) if actor_id else None, "c": str(company_id), "i": invoice_id}
  member = await session.scalar(
    text("SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:a AS uuid) AND role <> 'viewer'"), params
  )
  if actor_id is None or member is None:
    raise RpcError("not authorized to stage Peppol delivery", "42501")
  invoice_date = await session.scalar(
    text("""
      SELECT invoice_date FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)
        AND invoice_number IS NOT NULL AND status <> 'cancelled'
    """),
    params,
  )
  if invoice_date is None:
    raise RpcError("invoice not found or not eligible for Peppol staging", "P0002")
  retention = await session.scalar(
    text("""
      SELECT retention_expires_at FROM fiscal_periods WHERE company_id = CAST(:c AS uuid) AND :d BETWEEN period_start AND period_end
      ORDER BY period_end DESC LIMIT 1
    """),
    {**params, "d": invoice_date},
  )
  if retention is None:
    raise RpcError("Peppol delivery requires a fiscal period retention basis", "P0002")
  values = {
    **params,
    "rs": recipient_scheme,
    "ri": recipient_identifier,
    "cu": customization_id,
    "pr": profile_id,
    "f": filename,
    "x": xml_payload,
    "h": xml_sha256.lower(),
    "r": retention,
  }
  row = (
    (
      await session.execute(
        text("""
          INSERT INTO peppol_deliveries (company_id, user_id, invoice_id, recipient_scheme, recipient_identifier, customization_id, profile_id,
                                         filename, xml_payload, xml_sha256, retention_expires_at)
          VALUES (CAST(:c AS uuid), CAST(:a AS uuid), CAST(:i AS uuid), :rs, :ri, :cu, :pr, :f, :x, :h, :r)
          ON CONFLICT (company_id, invoice_id, xml_sha256) WHERE status NOT IN ('failed', 'no_route') DO NOTHING
          RETURNING *
        """),
        values,
      )
    )
    .mappings()
    .first()
  )
  if row is None:
    existing = (
      (
        await session.execute(
          text("""
            SELECT * FROM peppol_deliveries WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND xml_sha256 = :h
              AND status NOT IN ('failed', 'no_route')
          """),
          values,
        )
      )
      .mappings()
      .one()
    )
    return pg_row(existing)
  await session.execute(
    text("""
      INSERT INTO peppol_delivery_events (company_id, delivery_id, source, provider_event_code, normalized_status, raw_payload, event_sha256,
                                          verification_method, occurred_at)
      VALUES (CAST(:c AS uuid), :d, 'local', 'staged', 'staged',
              jsonb_build_object('invoice_id', CAST(:i AS uuid), 'idempotency_key', CAST(:k AS uuid), 'xml_sha256', CAST(:h AS text)), :h, 'local', :t)
    """),
    {**values, "d": row["id"], "k": row["idempotency_key"], "t": row["created_at"]},
  )
  return pg_row(row)


PEPPOL_FAKES = {"stage_peppol_delivery_as_actor": stage_peppol_delivery_as_actor}


# src/lib/sandbox/guard.ts isSandboxCompany
async def is_sandbox_company(session: AsyncSession, company_id: Any) -> bool:
  value = (await session.execute(text("SELECT is_sandbox FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one_or_none()
  return value is True
