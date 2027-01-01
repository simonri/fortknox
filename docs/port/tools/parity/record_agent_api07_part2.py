"""Record the company settings and dimension operations from Accounted (agent.api.07 part 2, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api07_part2.py     # writes tests/parity/agent/api07_part2_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

ID = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "5b1c0000-0000-4000-8000-000000000002"
SETTINGS = ("settings.get", "settings.update", "settings.update-tax-profile", "settings.update-bookkeeping-lock")
RULES = ("dimension-rules.list", "dimension-rules.create", "dimension-rules.update", "dimension-rules.delete")
DIMENSIONS = ("dimensions.list", "dimensions.create", "dimensions.update", "dimensions.delete")
IDS = [*SETTINGS, "dimensions.retag-lines", "dimensions.retag-log", *RULES, *DIMENSIONS]

TITLES: list[list[Any]] = [
  ["settings.update", {}],
  ["settings.update-tax-profile", {}],
  *(["settings.update-bookkeeping-lock", body] for body in ({}, {"bookkeeping_locked_through": None}, {"bookkeeping_locked_through": "2026-06-30"})),
  *(["dimension-rules.create", {"account_number": "4010", "rule_type": kind}] for kind in ("required", "default", "fixed", "other")),
  ["dimension-rules.update", {}],
  ["dimension-rules.delete", {}],
  ["dimensions.create", {"name": "Avdelning"}],
  ["dimensions.update", {}],
  ["dimensions.delete", {}],
]
UPGRADED: list[list[Any]] = [
  ["settings.update", params]
  for params in (
    {"changes": {"bankgiro": "5050-1055", "default_our_reference": "Anna"}},
    {"changes": {"default_our_reference": None}},
    {"changes": {"phone": "08-1"}},
    {"phone": "08-1"},
    {"changes": {"phone": "08-1"}, "company_id": "x"},
    {"changes": None},
    {"changes": [1]},
    {"changes": "x"},
    {},
  )
]
RESOURCES: list[list[Any]] = [
  [row]
  for row in (
    {},
    {"entity_type": "enskild_firma", "org_number": "198501011234"},
    {"entity_type": "enskild_firma", "org_number": ""},
    {"entity_type": "enskild_firma", "org_number": "1985"},
    {"entity_type": None, "org_number": "8501011234"},
    {"entity_type": "nope", "org_number": "5566778899"},
    {"entity_type": "aktiebolag", "org_number": "5566778899", "default_our_reference": "Anna", "company_name": "Acme AB", "unknown": 1},
    {"entity_type": "aktiebolag", "vat_registered": False, "aktiekapital": 25000, "invoice_send_order": ["email"], "accounting_method_correction_reason": "x"},
  )
]

GENERAL: list[dict[str, Any]] = [
  {},
  {"unknown": 1},
  {"company_name": "Acme AB", "unknown": 1, "other": 2},
  {"contact_person": "Anna", "default_our_reference": "Sneaky"},
  {"contact_person": None},
  {"contact_person": "x" * 201},
  *({"bankgiro": number} for number in ("991-2346", "991-2345", "9912346", "1", "", None, 9912346)),
  *({"plusgiro": number} for number in ("4567-4", "4567-5", "45674", "", None)),
  {"bankgiro": "991-2345", "plusgiro": "4567-5", "email": "nope"},
  *({"swedbank_signer_id": value} for value in ("123456789ori0001", "5566778899", "065566778899B001", "", None)),
  *({"swedbank_corporate_pay_id": value} for value in ("123456789CPO0001", "123456789ORI0001")),
  *({"nordea_signer_id": value} for value in ("nb 10000 123456", "NB1000/0123", "")),
  *({"nordea_agreement_id": value} for value in ("nb-123456", "N" * 36)),
  {"iban": "se45 5000 0000 0583 9825 7466", "bic": "ESSESESS", "swish": "1234567890"},
  {"invoice_payment_accounts": {"EUR": {"bank_name": "SEB"}}},
  {"registered_office": "  Umeå "},
  {"self_billing_acceptance_text": "  "},
  {"self_billing_prefix": "SF2"},
  {"voucher_series_labels": {"A": "Bank", "B": ""}},
  {"default_voucher_series_per_source_type": {"manual": "B", "nope": "C"}},
  {"reminder_fee_amount": 60.5},
  {"reminder_fee_amount": 59.995, "reminder_interest_rate_override": 0.115},
  {"invoice_qr_mode": "all"},
  {"invoice_send_order": ["email", "email"]},
  {"invoice_send_order": ["peppol", "email"], "ore_rounding": "yes"},
  *({key: value} for key, value in (("vat_registered", True), ("accounting_method", "cash"), ("bookkeeping_locked_through", "2026-01-31"))),
  {"invoice_email_texts": None},
  {"invoice_email_texts": {"sv": {"subject": "Faktura { Fakturanummer } {FÖRETAG}", "body": "{ocr} och {ocr2} och {} och {a{b}"}}},
  {"invoice_email_texts": {"en": {"subject": "Invoice {faktura_nr}"}, "sv": {"signoff": "{x}"}}},
  {"invoice_email_cc_addresses": [f"a{n}@example.se" for n in range(30)], "invoice_email_bcc_addresses": [f"b{n}@example.se" for n in range(30)]},
  {"invoice_email_cc_addresses": [f"a{n}@example.se" for n in range(200)]},
  {"next_invoice_number": 0, "reminder_days_level_1": 366, "salary_vacation_year_basis": "nope"},
]
TAX: list[dict[str, Any]] = [
  {},
  {"accounting_method_correction_reason": "Fel metod valdes vid start"},
  {"accounting_method": "cash", "accounting_method_correction_reason": " för kort "},
  {"vat_registered": True, "vat_number": "se 556677-889901", "moms_period": "quarterly"},
  {"vat_number": "556677"},
  {"preliminary_tax_first_due_date": "2027-02-12"},
  {"preliminary_tax_first_due_date": "2027-02-30"},
  {"preliminary_tax_first_due_date": None},
  {"aktiekapital": 25000.5, "antal_aktier": 0},
  {"aktiekapital": 25000, "antal_aktier": 500, "preliminary_tax_monthly": 1234.56},
  {"fiscal_year_start_month": 13},
  {"company_name": "Acme AB"},
]
LOCK: list[dict[str, Any]] = [
  {},
  {"acknowledge_filed_vat_periods": True},
  {"acknowledge_filed_vat_periods": "yes", "bookkeeping_locked_through": None},
  {"bookkeeping_locked_through": "2026-06-30", "acknowledge_filed_vat_periods": False},
  {"bookkeeping_locked_through": "30/6"},
  {"auto_lock_period_days": 30},
  {"auto_lock_period_days": 0},
  {"auto_lock_period_days": None, "vat_registered": True},
]
TAG = {"line_ids": [ID, OTHER], "dimensions": {"6": "P001"}, "reason": "Projektet saknades"}
RETAG: list[dict[str, Any]] = [
  {},
  TAG,
  *({**TAG, "mode": mode} for mode in ("merge", "replace", "other", None)),
  *({**TAG, "line_ids": ids} for ids in ([], ["x"], [ID] * 500, [ID] * 501, None)),
  *({**TAG, "dimensions": bag} for bag in ({}, {"6": ""}, {"6": "", "1": "KS01"}, {"0": "A"}, {"x": ""}, {"6": "a" * 41}, {"6": '{"'}, {"6": 1}, {"6": None}, "x")),
  *({**TAG, "reason": reason} for reason in ("  ab ", "  abc  ", "x" * 500, "x" * 501, 7, None)),
  {**TAG, "filter_summary": "konto 4010"},
  {**TAG, "filter_summary": "x" * 501},
  {**TAG, "unknown": 1},
]
LOG: list[dict[str, Any]] = [
  {},
  {"journal_entry_id": ID, "line_id": OTHER, "limit": "20", "offset": "40"},
  {"journal_entry_id": "x"},
  *({"limit": limit} for limit in (0, 1, 200, 201, 1.5, "abc", "", None, True)),
  *({"offset": offset} for offset in (-1, "1.5", None)),
  {"unknown": 1},
]
RULE = {"account_number": "4010", "dimension_id": ID, "rule_type": "required"}
RULE_CREATE: list[dict[str, Any]] = [
  {},
  RULE,
  {**RULE, "value_id": OTHER},
  *({**RULE, "rule_type": kind} for kind in ("default", "fixed", "other")),
  {**RULE, "rule_type": "fixed", "value_id": OTHER, "is_active": False},
  {**RULE, "account_number": "401", "dimension_id": "x"},
  {**RULE, "value_id": None},
  {**RULE, "account_number": 4010, "unknown": 1},
]
RULE_UPDATE: list[dict[str, Any]] = [
  {},
  {"is_active": False},
  {"rule_type": "required", "value_id": None},
  {"value_id": "x"},
  {"rule_type": None},
  {"is_active": None},
  {"account_number": "4010"},
]
CREATE: list[dict[str, Any]] = [
  {},
  {"name": "  Avdelning "},
  *({"name": name} for name in ("  ", "x" * 61, 7)),
  {"name": "Kund", "sie_dim_no": 21, "resets_annually": False, "parent_sie_dim_no": 1},
  {"name": "Kund", "parent_sie_dim_no": None},
  *({"name": "Kund", "sie_dim_no": number} for number in (0, 9999, 10000, 1.5, "21", None)),
  {"name": "Kund", "parent_sie_dim_no": 0, "unknown": 1},
]
UPDATE: list[dict[str, Any]] = [
  {},
  {"name": " "},
  {"name": ""},
  {"name": "x" * 81, "sort_order": -1},
  {"is_active": False, "sort_order": 0},
  {"is_active": None},
  {"sie_dim_no": 21},
]
PARSED: list[list[Any]] = [
  *([op, {}] for op in IDS),
  *([op, body] for op in ("settings.get", "dimensions.list") for body in ({"unknown": 1},)),
  *(["settings.update", body] for body in GENERAL),
  *(["settings.update-tax-profile", body] for body in TAX),
  *(["settings.update-bookkeeping-lock", body] for body in LOCK),
  *(["dimensions.retag-lines", body] for body in RETAG),
  *(["dimensions.retag-log", body] for body in LOG),
  *(["dimension-rules.list", {"account_number": account}] for account in ("4010", "401", 4010, None)),
  *(["dimension-rules.create", body] for body in RULE_CREATE),
  *(["dimension-rules.update", {"account_dimension_rule_id": ID, **body}] for body in RULE_UPDATE),
  *(["dimension-rules.update", body] for body in ({"is_active": True}, {"account_dimension_rule_id": "x"})),
  *(["dimension-rules.delete", {"account_dimension_rule_id": rule}] for rule in (ID, "x", None)),
  *(["dimensions.create", body] for body in CREATE),
  *(["dimensions.update", {"dimension_id": ID, **body}] for body in UPDATE),
  *(["dimensions.update", body] for body in ({"name": "Kund"}, {"dimension_id": "x"})),
  *(["dimensions.delete", {"dimension_id": dimension}] for dimension in (ID, "x", None)),
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api07_part2_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api07_part2_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("upgraded", "upgraded", UPGRADED)
record("resource", "resources", RESOURCES)
record("parse", "inputs", PARSED)
record("parseStagedRetag", "staged_retag", [[body] for body in RETAG])
