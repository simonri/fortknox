"""TS-behavior fakes for the owner-module stubs the parties routes reach (parties.api.01). Each replaces its stub only
while the stub's body still raises PortStub (fake_if_stubbed), so the cases run the real port once the owner lands.
Each fake is the TS function it stands in for, translated line for line; the tables are the TS's own.

- salary: src/lib/salary/personnummer.ts encryptPersonnummer / decryptPersonnummer (dev key; AES-256-GCM, hex)
- vat: src/lib/vat/country-codes.ts normalizeCountryCode, defaultCountryForParty, checkCountryConsistency
  (+ eu-countries.ts), and vies-client.ts vatValidationColumns; validateVatNumber is the TS tests' own mock (never
  reach VIES from a unit test), answered by the `vies` fixture
- invoicing: syncDraftVatHeadersForCustomer, ported by invoicing.api.13: a spy that records the call and runs the
  real sync
- purchasing: src/lib/bankgiro/luhn.ts luhnValidate (tenancy's fake), which normalizeOrgNumber checks with
- workspace: src/lib/legal/data-choices-store.ts companiesWithPoolingOff, isPoolingOn, isAiSwitchedOff (uncached)
- reports/import_export: the xlsx column builders and parseExportFormat; buildRegisterExport is NOT faked (the
  xlsx/csv byte cases are needs_stub)
"""

import hashlib
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from api.common.observability.redact import iso_string
from api.invoices import service as invoices_service
from api.payment_files import service as payment_files_service
from api.reports import service as reports_service
from api.salary import service as salary_service
from api.sie import service as sie_service
from api.tests.tenancy import owner_fakes as tenancy_fakes
from api.vat import service as vat_service
from api.workspace import service as workspace_service
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text


def fake_if_stubbed(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, fake: Any) -> None:
  if "PortStub" in getattr(module, name).__code__.co_names:
    monkeypatch.setattr(module, name, fake)


# ── salary/personnummer.ts ───────────────────────────────────────────────────────────────────────────────────────

_IV_LENGTH = 12
_TAG_LENGTH = 16


def _encryption_key() -> bytes:
  env_key = os.environ.get("PERSONNUMMER_ENCRYPTION_KEY")
  if not env_key:
    # Dev-only deterministic key: scryptSync('dev-only-key', 'gnubok-dev-salt', 32) (N=16384, r=8, p=1).
    return hashlib.scrypt(b"dev-only-key", salt=b"gnubok-dev-salt", n=16384, r=8, p=1, dklen=32)
  return hashlib.scrypt(env_key.encode(), salt=b"gnubok-pnr-salt", n=16384, r=8, p=1, dklen=32)


def encrypt_personnummer(personnummer: str) -> str:
  iv = os.urandom(_IV_LENGTH)
  sealed = AESGCM(_encryption_key()).encrypt(iv, personnummer.encode("utf-8"), None)
  return iv.hex() + sealed.hex()


def decrypt_personnummer(encrypted: str) -> str:
  if re.fullmatch(r"\d{12}", encrypted):
    return encrypted
  iv = bytes.fromhex(encrypted[: _IV_LENGTH * 2])
  rest = bytes.fromhex(encrypted[_IV_LENGTH * 2 :])
  if len(rest) < _TAG_LENGTH:
    raise ValueError("Invalid authentication tag length")
  return AESGCM(_encryption_key()).decrypt(iv, rest, None).decode("utf-8")


# ── vat/country-codes.ts ─────────────────────────────────────────────────────────────────────────────────────────

# eu-countries.ts EU_COUNTRIES: code, Swedish name, English name, VIES prefix.
EU_COUNTRIES = [
  ("AT", "Österrike", "Austria", "AT"),
  ("BE", "Belgien", "Belgium", "BE"),
  ("BG", "Bulgarien", "Bulgaria", "BG"),
  ("HR", "Kroatien", "Croatia", "HR"),
  ("CY", "Cypern", "Cyprus", "CY"),
  ("CZ", "Tjeckien", "Czech Republic", "CZ"),
  ("DK", "Danmark", "Denmark", "DK"),
  ("EE", "Estland", "Estonia", "EE"),
  ("FI", "Finland", "Finland", "FI"),
  ("FR", "Frankrike", "France", "FR"),
  ("DE", "Tyskland", "Germany", "DE"),
  ("GR", "Grekland", "Greece", "EL"),
  ("HU", "Ungern", "Hungary", "HU"),
  ("IE", "Irland", "Ireland", "IE"),
  ("IT", "Italien", "Italy", "IT"),
  ("LV", "Lettland", "Latvia", "LV"),
  ("LT", "Litauen", "Lithuania", "LT"),
  ("LU", "Luxemburg", "Luxembourg", "LU"),
  ("MT", "Malta", "Malta", "MT"),
  ("NL", "Nederländerna", "Netherlands", "NL"),
  ("PL", "Polen", "Poland", "PL"),
  ("PT", "Portugal", "Portugal", "PT"),
  ("RO", "Rumänien", "Romania", "RO"),
  ("SK", "Slovakien", "Slovakia", "SK"),
  ("SI", "Slovenien", "Slovenia", "SI"),
  ("ES", "Spanien", "Spain", "ES"),
  ("SE", "Sverige", "Sweden", "SE"),
]
_EU_CODES = {c for c, *_ in EU_COUNTRIES}

NON_EU_COUNTRIES = [
  ("NO", "Norge", "Norway"),
  ("GB", "Storbritannien", "United Kingdom"),
  ("CH", "Schweiz", "Switzerland"),
  ("IS", "Island", "Iceland"),
  ("LI", "Liechtenstein", "Liechtenstein"),
  ("US", "USA", "United States"),
  ("CA", "Kanada", "Canada"),
  ("MX", "Mexiko", "Mexico"),
  ("BR", "Brasilien", "Brazil"),
  ("AU", "Australien", "Australia"),
  ("NZ", "Nya Zeeland", "New Zealand"),
  ("JP", "Japan", "Japan"),
  ("CN", "Kina", "China"),
  ("HK", "Hongkong", "Hong Kong"),
  ("KR", "Sydkorea", "South Korea"),
  ("IN", "Indien", "India"),
  ("SG", "Singapore", "Singapore"),
  ("TH", "Thailand", "Thailand"),
  ("AE", "Förenade Arabemiraten", "United Arab Emirates"),
  ("IL", "Israel", "Israel"),
  ("TR", "Turkiet", "Turkey"),
  ("UA", "Ukraina", "Ukraine"),
  ("RS", "Serbien", "Serbia"),
  ("ZA", "Sydafrika", "South Africa"),
  ("CO", "Colombia", "Colombia"),
  ("CW", "Curaçao", "Curaçao"),
  ("KN", "Saint Kitts och Nevis", "Saint Kitts and Nevis"),
]

_NAME_ALIASES = {
  "sverige": "SE",
  "sweden": "SE",
  "deutschland": "DE",
  "holland": "NL",
  "the netherlands": "NL",
  "nederlanderna": "NL",
  "osterrike": "AT",
  "czech republic": "CZ",
  "czechia": "CZ",
  "tjeckien": "CZ",
  "republic of ireland": "IE",
  "usa": "US",
  "united states of america": "US",
  "u.s.a.": "US",
  "uk": "GB",
  "england": "GB",
  "great britain": "GB",
  "britain": "GB",
  "united kingdom of great britain and northern ireland": "GB",
  "norway": "NO",
  "norge": "NO",
  "schweiz": "CH",
  "switzerland": "CH",
  "suisse": "CH",
  "south korea": "KR",
  "republic of korea": "KR",
  "hong kong": "HK",
  "uae": "AE",
  "turkiye": "TR",
  "türkiye": "TR",
  "st kitts & nevis": "KN",
  "st kitts and nevis": "KN",
  "st. kitts and nevis": "KN",
  "saint kitts & nevis": "KN",
}


def _fold_name(value: str) -> str:
  return re.sub(r"\.+$", "", re.sub(r"\s+", " ", value.strip().lower()))


_NAME_TO_CODE: dict[str, str] = {}
for _code, _sv, _en, *_ in [*EU_COUNTRIES, *NON_EU_COUNTRIES]:
  _NAME_TO_CODE[_fold_name(_sv)] = _code
  _NAME_TO_CODE[_fold_name(_en)] = _code
for _alias, _code in _NAME_ALIASES.items():
  _NAME_TO_CODE[_fold_name(_alias)] = _code


def normalize_country_code(raw: str | None) -> str | None:
  if raw is None:
    return None
  trimmed = raw.strip()
  if not trimmed:
    return None
  upper = trimmed.upper()
  if re.fullmatch(r"[A-Z]{2}", upper):
    return {"EL": "GR", "UK": "GB"}.get(upper, upper)
  return _NAME_TO_CODE.get(_fold_name(trimmed))


_EU_TRADE_VAT_PREFIXES = {p for *_, p in EU_COUNTRIES} | {"XI"}
_VAT_TERRITORY_OF = {"MC": "FR"}


def _vat_prefix_for_country(code: str) -> str:
  member = _VAT_TERRITORY_OF.get(code, code)
  return "EL" if member == "GR" else member


def _is_eu_trade_vat_prefix(prefix: str | None) -> bool:
  return bool(prefix) and prefix != "SE" and prefix in _EU_TRADE_VAT_PREFIXES


def _is_eu_vat_area_country(code: str) -> bool:
  return code.upper() in _EU_CODES or code in _VAT_TERRITORY_OF


def _vat_number_country_prefix(vat_number: str | None) -> str | None:
  if not vat_number:
    return None
  cleaned = re.sub(r"[\s.\-]", "", vat_number).upper()
  match = re.match(r"([A-Z]{2})", cleaned)
  return match.group(1) if match else None


def default_country_for_party(party_type: str, vat_number: str | None = None) -> str | None:
  if party_type == "eu_business":
    prefix = _vat_number_country_prefix(vat_number)
    if not prefix:
      return None
    code = "GR" if prefix == "EL" else prefix
    return code if code != "SE" and code in _EU_CODES else None
  if party_type == "non_eu_business":
    return None
  return "SE"


def check_country_consistency(*, party_type: str, country: str | None, vat_number: str | None = None) -> str | None:
  code = normalize_country_code(country)
  if not code:
    return None
  if party_type == "swedish_business":
    return None if code == "SE" else "SWEDISH_BUSINESS_REQUIRES_SE"
  if party_type == "eu_business":
    if code == "SE":
      return "EU_BUSINESS_COUNTRY_IS_SE"
    prefix = _vat_number_country_prefix(vat_number)
    if _is_eu_vat_area_country(code):
      if prefix and prefix != _vat_prefix_for_country(code):
        return "VAT_PREFIX_COUNTRY_MISMATCH"
      return None
    return None if _is_eu_trade_vat_prefix(prefix) else "EU_BUSINESS_REQUIRES_EU_COUNTRY"
  if party_type == "non_eu_business":
    return "NON_EU_BUSINESS_REQUIRES_NON_EU_COUNTRY" if code in _EU_CODES else None
  return None


# ── vat/vies-client.ts vatValidationColumns ──────────────────────────────────────────────────────────────────────


def vat_validation_columns(result: dict[str, Any], previous_vat_number: str | None, next_vat_number: str) -> dict[str, Any] | None:
  if result.get("unavailable"):

    def normalize(v: str) -> str:
      return re.sub(r"\s", "", v).upper()

    if previous_vat_number and normalize(previous_vat_number) == normalize(next_vat_number):
      return None
    return {"vat_number_validated": False, "vat_number_validated_at": None}
  return {"vat_number_validated": result.get("valid"), "vat_number_validated_at": iso_string(datetime.now(UTC)) if result.get("valid") else None}


# ── reports/xlsx-export.ts column builders, register-export.ts parseExportFormat ─────────────────────────────────


def _column(fmt: str) -> Callable[[str], dict[str, Any]]:
  return lambda header: {"header": header, "format": fmt}


def parse_export_format(raw: str | None) -> str:
  return "csv" if raw == "csv" else "xlsx"


class Vies:
  """What the `validateVatNumber` mock answers (the TS tests' vi.mock of vies-client), and what it was asked."""

  def __init__(self) -> None:
    self.result: dict[str, Any] | Exception = {"valid": False}
    self.calls: list[str] = []

  async def validate(self, raw: str) -> dict[str, Any]:
    self.calls.append(raw)
    if isinstance(self.result, Exception):
      raise self.result
    return self.result


# ── legal/data-choices-store.ts ───────────────────────────────────────────────────────────────────────────────────


async def companies_with_pooling_off(session: Any, company_ids: Any) -> set[str]:
  rows = await session.execute(
    text("""
      SELECT company_id::text FROM company_capability_config
      WHERE capability_key = 'data:pooling' AND enabled = false AND company_id = ANY(CAST(:ids AS uuid[]))
      UNION
      SELECT company_id::text FROM company_settings WHERE is_sandbox AND company_id = ANY(CAST(:ids AS uuid[]))
    """),
    {"ids": [str(i) for i in company_ids]},
  )
  return set(rows.scalars().all())


async def is_pooling_on(session: Any, company_id: str) -> bool:
  return str(company_id) not in await companies_with_pooling_off(session, [company_id])


async def is_ai_switched_off(session: Any, company_id: str, now: float | None = None) -> bool:
  row = await session.execute(
    text("SELECT enabled FROM company_capability_config WHERE company_id = CAST(:c AS uuid) AND capability_key = 'ai'"), {"c": str(company_id)}
  )
  return row.scalar_one_or_none() is False


def install(monkeypatch: pytest.MonkeyPatch, vies: Vies, synced: list[str]) -> None:
  """Install the fakes; sync_draft_vat_headers_for_customer (ported by invoicing.api.13) is spied: each call appends
  '<company>:<customer>' to `synced` and runs the real sync."""
  real_sync = invoices_service.sync_draft_vat_headers_for_customer

  async def sync_draft_vat_headers_for_customer(session: Any, company_id: Any, customer_id: Any) -> int:
    synced.append(f"{company_id}:{customer_id}")
    return await real_sync(session, company_id, customer_id)

  fake_if_stubbed(monkeypatch, salary_service, "encrypt_personnummer", encrypt_personnummer)
  fake_if_stubbed(monkeypatch, salary_service, "decrypt_personnummer", decrypt_personnummer)
  fake_if_stubbed(monkeypatch, vat_service, "normalize_country_code", normalize_country_code)
  fake_if_stubbed(monkeypatch, vat_service, "default_country_for_party", default_country_for_party)
  fake_if_stubbed(monkeypatch, vat_service, "check_country_consistency", check_country_consistency)
  fake_if_stubbed(monkeypatch, vat_service, "vat_validation_columns", vat_validation_columns)
  # Never reach VIES from a unit test (the TS tests mocked validateVatNumber the same way).
  monkeypatch.setattr(vat_service, "validate_vat_number", vies.validate)
  monkeypatch.setattr(invoices_service, "sync_draft_vat_headers_for_customer", sync_draft_vat_headers_for_customer)
  fake_if_stubbed(monkeypatch, reports_service, "text_column", _column("text"))
  fake_if_stubbed(monkeypatch, reports_service, "decimal_column", _column("decimal"))
  fake_if_stubbed(monkeypatch, reports_service, "integer_column", _column("integer"))
  fake_if_stubbed(monkeypatch, sie_service, "parse_export_format", parse_export_format)
  # purchasing's luhnValidate, which normalizeOrgNumber checks the org number with (the registry lookup key).
  fake_if_stubbed(monkeypatch, payment_files_service, "luhn_validate", tenancy_fakes.luhn_validate)
  fake_if_stubbed(monkeypatch, workspace_service, "companies_with_pooling_off", companies_with_pooling_off)
  fake_if_stubbed(monkeypatch, workspace_service, "is_pooling_on", is_pooling_on)
  fake_if_stubbed(monkeypatch, workspace_service, "is_ai_switched_off", is_ai_switched_off)
