"""Record the årsredovisning and cash account operations from Accounted (agent.api.07 part 1, PLAN §6.2).

docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api07_part1.py     # writes tests/parity/agent/api07_part1_*.expected.json.gz"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

PERIOD = "7c2b0000-0000-4000-8000-000000000001"
OTHER = "5b1c0000-0000-4000-8000-000000000002"
HASH = "9f86d081" * 8
AR = ["update-narrative", "update-compliance", "create-version", "list-signatories", "add-signatory", "record-signature", "request-signatures"]
IDS = [
  *(f"arsredovisning.{verb}" for verb in (*AR, "remove-signatory", "validate-ixbrl")),
  *(f"cash-accounts.{verb}" for verb in ("create", "update", "set-primary", "set-payee-default", "change-ledgers")),
]

TITLES: list[list[Any]] = [
  ["arsredovisning.update-narrative", {}],
  ["arsredovisning.update-compliance", {}],
  *(["arsredovisning.create-version", {"action": action}] for action in ("snapshot", "finalize")),
  ["arsredovisning.add-signatory", {"role": "VD", "signer_name": "Anna Andersson"}],
  ["arsredovisning.request-signatures", {}],
  *(["cash-accounts.create", {"name": "Eurokort", **kind}] for kind in ({}, {"kind": "bank"}, {"kind": "card"})),
  ["cash-accounts.update", {}],
  ["cash-accounts.set-primary", {}],
  ["cash-accounts.set-payee-default", {"currency": "EUR"}],
  *(["cash-accounts.change-ledgers", body] for body in ({}, {"accounts": [1]}, {"accounts": [1, 2]})),
]
PINNED: list[list[Any]] = [
  ["arsredovisning.create-version", {"fiscal_period_id": PERIOD, "action": "finalize"}, {"content_hash": HASH}],
  ["arsredovisning.create-version", {"fiscal_period_id": PERIOD, "action": "finalize", "expected_content_hash": "1" * 64}, {"content_hash": HASH}],
]

NARRATIVE: list[dict[str, Any]] = [
  {},
  {"unknown": 1},
  {"description": "Text", "agm_date": "2027-05-20", "proposed_dividend": 100.005},
  {"description": None},
  {"description": 7},
  {"agm_date": "2027-02-30"},
  {"parent_company_org_number": "19800101-1234"},
  {"agm_disposition_outcome": "alternative_decision"},
  {"omit_kassaflodesanalys": True, "equity_movement_overrides": {OTHER: None}},
  {"disclosure_answers": {"nope": {"applies": True}}},
]
COMPLIANCE: list[dict[str, Any]] = [
  {},
  {"unknown": 1},
  {"is_public_limited_company": False, "k2_assessment_confirmed": True},
  {"is_public_limited_company": None, "building_revenue_share_pct": 12.5},
  {"building_revenue_share_pct": 101},
  {"parent_group_size": "huge"},
]
SIGNER = {"first_name": "Anna", "last_name": "Andersson", "role": "VD"}
VERSION: list[dict[str, Any]] = [
  {},
  {"action": "finalize", "certificate_signer": SIGNER},
  {"action": "snapshot", "expected_content_hash": HASH},
  {"action": "snapshot", "expected_content_hash": HASH.upper()},
  {"action": "snapshot", "expected_content_hash": None},
  {"action": "file"},
  {"action": "snapshot", "proposed_dividend": 5},
  {"action": "finalize", "certificate_signer": {**SIGNER, "role": "Auktoriserad revisor"}},
]
SIGNATORY: list[dict[str, Any]] = [
  {},
  {"role": "VD", "signer_name": "  Anna Andersson "},
  {"role": "VD", "signer_name": "19800101-1234"},
  {"role": "Kassör", "signer_name": ""},
  {"role": "VD", "signer_name": "Anna", "unknown": 1},
]
SIGNED = {
  "status": "signed",
  "annual_report_version_id": OTHER,
  "signing_method": "paper_original",
  "evidence_reference": " archive:AR-2026-1 ",
  "signed_at": "2027-03-05T10:00:00Z",
}
RECORD: list[dict[str, Any]] = [
  {},
  SIGNED,
  {key: value for key, value in SIGNED.items() if key != "signed_at"},
  {"status": "signed"},
  {**SIGNED, "evidence_reference": "in the binder"},
  {**SIGNED, "evidence_reference": "  "},
  {**SIGNED, "signing_method": "bankid"},
  {**SIGNED, "signing_method": "bolagsverket"},
  {**SIGNED, "signed_at": "2027-03-05"},
  {**SIGNED, "signed_at": None},
  {**SIGNED, "annual_report_version_id": "x"},
  {**SIGNED, "status": "declined"},
  {"status": "declined"},
  {"status": "declined", "signing_method": "bankid"},
  {"status": "pending"},
  {"status": "declined", "unknown": 1},
]
BOARD: list[dict[str, Any]] = [
  {},
  {"signers": []},
  {"signers": [{"signature_id": OTHER}]},
  {"signers": [{"signature_id": OTHER, "email": " anna@example.se ", "user_id": OTHER}], "message": "Hej", "expires_in_days": 14, "send_email": False},
  {"signers": [{"signature_id": OTHER, "email": None, "user_id": None}], "message": None, "expires_in_days": None},
  {"signers": [{"signature_id": OTHER, "email": "anna"}]},
  {"signers": [{"signature_id": OTHER, "email": "a" * 250 + "@example.se"}]},
  {"signers": [{"signature_id": "x", "personal_number": "198001011234"}]},
  {"signers": [{"signature_id": OTHER}] * 21},
  *({"signers": [], "expires_in_days": days} for days in (0, 1, 90, 91, 1.5)),
  {"signers": [], "message": "x" * 1001},
  {"signers": [], "send_email": None},
  {"signers": [], "unknown": 1},
]
IXBRL: list[dict[str, Any]] = [
  {},
  {"version_id": OTHER},
  {"version_id": "x"},
  {"version_id": None},
  *({"proposed_dividend": amount} for amount in (100, "100.5", "", None, "abc", -1, "-1", True)),
  {"unknown": 1},
]
CASH_CREATE: list[dict[str, Any]] = [
  {},
  {"name": "Sparkonto", "currency": "SEK", "payee": {"bank_name": "SEB", "bankgiro": "5050-1234"}},
  {"name": " ", "currency": "XXX"},
  *({"name": "Konto", "currency": "SEK", "ledger_account": account} for account in ("1931", "1910", "2890", 1931, "19")),
  {"name": "Kort", "currency": "SEK", "kind": "card", "card_issuer": "eurocard", "ledger_account": "2890", "card_last4": ["1234", "1234"]},
  {"name": "Kort", "currency": "SEK", "kind": "card", "ledger_account": "2893", "payee": {}, "invoice_payee": True},
  {"name": "Konto", "currency": "SEK", "card_issuer": "amex", "voucher_series": "K"},
  {"name": "Konto", "currency": "SEK", "unknown": 1},
]
CASH_UPDATE: list[dict[str, Any]] = [
  {},
  {"bankgiro": "5050-1234", "invoice_payee": True},
  {"voucher_series": None},
  {"voucher_series": "kk"},
  {"iban": "se45 5000 0000 0583 9825 7466", "enabled": False},
  {"iban": ""},
  {"name": " "},
  {"ledger_account": "1931"},
]
MOVE = {"cash_account_id": OTHER, "ledger_account": "1931"}
PARSED: list[list[Any]] = [
  *([op, {}] for op in IDS),
  *([f"arsredovisning.{op}", {"fiscal_period_id": "x"}] for op in (*AR, "remove-signatory", "validate-ixbrl")),
  *(["arsredovisning.update-narrative", {"fiscal_period_id": PERIOD, **body}] for body in NARRATIVE),
  *(["arsredovisning.update-compliance", {"fiscal_period_id": PERIOD, **body}] for body in COMPLIANCE),
  *(["arsredovisning.create-version", {"fiscal_period_id": PERIOD, **body}] for body in VERSION),
  *(["arsredovisning.list-signatories", {"fiscal_period_id": PERIOD, **body}] for body in ({}, {"unknown": 1})),
  *(["arsredovisning.add-signatory", {"fiscal_period_id": PERIOD, **body}] for body in SIGNATORY),
  *(["arsredovisning.record-signature", {"fiscal_period_id": PERIOD, "signature_id": OTHER, **body}] for body in RECORD),
  *(["arsredovisning.request-signatures", {"fiscal_period_id": PERIOD, "version_id": OTHER, **body}] for body in BOARD),
  *(["arsredovisning.remove-signatory", {"fiscal_period_id": PERIOD, **body}] for body in ({"signature_id": OTHER}, {"signature_id": "x"}, {})),
  *(["arsredovisning.validate-ixbrl", {"fiscal_period_id": PERIOD, **body}] for body in IXBRL),
  *(["cash-accounts.create", body] for body in CASH_CREATE),
  *(["cash-accounts.update", {"cash_account_id": OTHER, **body}] for body in CASH_UPDATE),
  *(["cash-accounts.update", body] for body in ({"cash_account_id": "x"}, {"cash_account_id": "x", "name": " "}, {"bankgiro": "1"})),
  *(["cash-accounts.set-primary", {"cash_account_id": account}] for account in (OTHER, "x", None)),
  *(["cash-accounts.set-payee-default", {"currency": currency, "cash_account_id": OTHER}] for currency in ("EUR", "XXX", None)),
  *(["cash-accounts.set-payee-default", {"currency": "EUR", **account}] for account in ({}, {"cash_account_id": None}, {"cash_account_id": "x"})),
  *(["cash-accounts.change-ledgers", {"accounts": accounts}] for accounts in ([], [MOVE], [MOVE] * 50, [MOVE] * 51, "x")),
  *(["cash-accounts.change-ledgers", {"accounts": [{**MOVE, **field}]}] for field in ({"ledger_account": 1931}, {"ledger_account": "19"}, {"unknown": 1})),
  ["cash-accounts.change-ledgers", {"accounts": [MOVE], "unknown": 1}],
]


def record(export: str, name: str, cases: list[list[Any]]) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json") as fixture:
    json.dump({"cases": [{"args": args} for args in cases]}, fixture)
    fixture.flush()
    out = OUT / f"api07_part1_{name}.expected.json.gz"
    # react-server: the services the operations import are server-only.
    command = ["node", str(HERE / "run.mjs"), "parity:agent_api07_part1_oracle.ts", export, fixture.name, "--conditions", "react-server", "--out", str(out)]
    subprocess.run(command, check=True)


record("ids", "ids", [[]])
record("shape", "shapes", [[op] for op in IDS])
record("inputOutline", "input_fields", [[op] for op in IDS])
record("outputOutline", "output_fields", [[op] for op in IDS])
record("title", "titles", TITLES)
record("pinned", "pinned", PINNED)
record("parse", "inputs", PARSED)
