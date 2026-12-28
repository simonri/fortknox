"""The rows record_reports_behandlingshistorik.py feeds the behandlingshistorik: audit rows of every audited table and action with
states drawn from the keys the report reads, and whole years with rows from every source. Seeded, so a re-record is byte for byte."""

import random
import re
from pathlib import Path
from typing import Any

SOURCE = "src/lib/reports/behandlingshistorik.ts"
IDS = ["entry-1", "entry-2", "entry-3", "user-1", "user-2"]
TIMES = ["2026-03-10T10:00:00+00:00", "2026-03-10T10:00:12.345678+00:00", "2026-07-01T22:30:00+02:00", "2025-12-31T23:59:59.999Z", "2027-01-15T08:00:00Z"]
WORDS = ["", "Hyra mars", "Åkeri & Son <AB>", "a" * 79, "å" * 81, "x" * 79 + "\U0001f600y", "0", "true"]
NUMBERS: list[Any] = [0, 1, -700, 5000, 12345.5, 0.3142, 1e21, 1.005, 100, 30000.0, 0.00001]
CODES = [
  *("quarterly", "monthly", "cash", "accrual", "invoice", "company", "suggestion", "revoked", "superseded", "archived", "active", "disconnected"),
  *("bank_line", "clearing", "reminder", "collection", "invoice", "successiv", "fardigstallande", "all", "any", "eu_services", "standard_25"),
  *("reverse_charge", "none", "api_key", "service_account", "booking_review", "supplier_invoice", "manual", "system", "tax_account", "storno"),
  *("create_supplier_invoice_from_inbox", "package:payroll", "package:assets", "package:nope", "ai", "data:contribution", "data:pooling"),
  *("supplier_invoice_duplicate_payment", "invoice_duplicate_payment", "accounting_method_mid_year", "transaction_duplicate", "other_guard"),
  *("already_booked", "name_amount_fuzzy", "draft", "posted", "reversed", "cancelled", "employee", "a_skatt", "procentregeln", "tjansteman"),
]
SCALARS: list[Any] = [None, None, True, False, *NUMBERS, *WORDS, *TIMES[:2]]
CONTAINERS: list[Any] = [None, ["read", "write"], [], {}, {"import": "A", "manual": 3}, {"2": "b", "1": None}]
CONTAINER_KEYS = {"scopes", "default_dimensions", "default_voucher_series_per_source_type", "default_dimension_values", "conditions", "lines"}
GUARD_KEYS = [
  *("guard", "from", "to", "reason", "fiscal_year", "posted_entries", "method_timed_entries", "supplier_invoice_number", "invoice_number"),
  *("payment_amount", "payment_currency", "payment_date", "payment_account", "detector_failed", "candidates", "journal_entry_id"),
]
GRANT_KEYS = [
  *("counterparty_label", "counterparty_key", "operation_type", "amount_limit_sek", "version", "account_number", "vat_treatment", "supplier_id"),
  *("item_lines", "reverse_charge_kind", "line_accounts", "monthly_limit_sek", "credential_scope", "valid_from", "revoked_at", "revoked_reason"),
]
POLICY_KEYS = [
  *("enabled", "threshold_amount", "mode", "attesters", "preparer_may_attest", "two_step_from_sek", "pre_attesters", "project_attesters"),
  "updated_by",
]
TABLE_KEYS = {
  "journal_entries": [
    *("status", "voucher_series", "voucher_number", "description", "entry_date", "notes", "lines", "reversed_by_id"),
    *("preset_committed_at", "wall_clock", "jwt_role"),
  ],
  "chart_of_accounts": ["account_number", "account_name", "account_type", "default_vat_code"],
  "company_settings": ["company_name", "entity_type", "accounting_method", "moms_period"],
  "fiscal_periods": [
    *("name", "period_start", "period_end", "locked_at", "is_closed", "closed_at", "closed_externally", "confirmation", "resumed"),
    *("superseded_annual_report_version_ids", "voided_signature_request_ids"),
  ],
  "api_keys": ["name", "key_prefix", "scopes", "expires_at", "revoked_at"],
  "service_accounts": ["name", "revoked_at"],
  "company_capability_config": ["capability_key", "enabled", "source"],
  "company_grants": GRANT_KEYS,
  "company_grant_settings": ["paused"],
  "company_attest_policies": POLICY_KEYS,
  "company_attest_limits": ["scope", "max_amount_sek"],
  "company_attest_substitutes": ["starts_on", "ends_on"],
  "booking_review_rules": [
    *("accounts", "counterparty_label", "counterparty_key", "amount_from_sek", "vat_treatment", "version", "note", "valid_from"),
    *("revoked_at", "revoked_reason"),
  ],
  "contract_revenue_settings": ["method", "revenue_account", "updated_at"],
  "document_attachments": ["file_name"],
  "salary_payroll_config": ["id", "config_year", "created_at", "employer_fee_rate", "code", "Ö", "a", "B"],
  "mail_connections": ["email_address", "scopes", "provider_revocation"],
  "collection_connections": ["display_name", "state", "terms_version", "catalogue_terms_version", "dpa_version"],
  "sie_imports": ["filename"],
  "sie_import_chunks": ["import_id", "phase", "chunk_no", "payload_hash", "entries"],
  "bank_file_imports": ["filename"],
  "employees": ["first_name", "last_name"],
  "dimensions": ["name"],
  "dimension_values": ["code", "name", "is_active"],
  "account_dimension_rules": ["account_from", "account_to", "requirement"],
  "accrual_schedules": ["description"],
  "mapping_rules": ["rule_name"],
  "categorization_templates": ["counterparty_name", "confidence"],
  "booking_template_library": ["name"],
  "cash_accounts": ["name", "ledger_account", "deleted_transactions"],
  "invoice_payee_defaults": ["currency", "cash_account_id"],
  "skattekonto_transactions": ["journal_entry_id", "is_ignored", "belopp_skatteverket", "transaktionsdatum", "transaktionstext", "status"],
  "transactions": ["journal_entry_id", "date", "description", "amount", "currency"],
  "transaction_voucher_links": ["journal_entry_id", "transaction_id", "role", "allocated_amount"],
}
"""The keys the normalisers read besides the labelled ones, with a few they leave alone."""

FIELD_LISTS = {
  "company_settings": "SETTINGS_FIELDS",
  "chart_of_accounts": "ACCOUNT_FIELDS",
  "fiscal_periods": "PERIOD_FIELDS",
  "api_keys": "API_KEY_FIELDS",
  "employees": "EMPLOYEE_PAY_FIELDS",
  "cash_accounts": "CASH_ACCOUNT_FIELDS",
  "mapping_rules": "MAPPING_RULE_FIELDS",
  "categorization_templates": "CATEGORIZATION_TEMPLATE_FIELDS",
  "booking_template_library": "BOOKING_TEMPLATE_FIELDS",
  "accrual_schedules": "ACCRUAL_FIELDS",
  "collection_connections": "COLLECTION_CONNECTION_FIELDS",
  "invoice_payee_defaults": "INVOICE_PAYEE_DEFAULT_FIELDS",
  "dimensions": "DIMENSION_FIELDS",
}
SHAPED: dict[str, list[Any]] = {
  "lines": [None, [], [{"account_number": "1930", "debit_amount": 100, "credit_amount": 0}, {"account_number": None, "debit_amount": None}]],
  "entries": [None, [], [{"id": "entry-7", "series": "A", "voucherNumber": 7}, {"id": "entry-8", "series": None, "voucherNumber": None}]],
  "item_lines": [None, [], ["3740:0", "6212:25"], ["6540"]],
  "line_accounts": [None, [], ["1930", "2641"]],
  "accounts": [None, [], ["6250"], ["6250", "5410"]],
  "attesters": [[], ["a"], ["b"], ["a", "b"], None],
  "pre_attesters": [[], ["a"], None],
  "project_attesters": [{}, {"P1": ["a"]}, {"P1": ["a"], "P2": []}, None],
  "confirmation": [None, {"annual_report_not_signed_adopted_or_filed": True}, {"annual_report_not_signed_adopted_or_filed": "ja"}],
  "candidates": [
    None,
    [],
    [
      {"date": "2026-05-11", "amount": -1000, "match_reason": "already_booked", "journal_entry_id": "entry-2"},
      {"date": None, "amount": None, "match_reason": "unknown_reason", "journal_entry_id": "entry-9"},
      {},
    ],
  ],
  "voucher_number": [None, 1, 12, 400],
  "voucher_series": [None, "A", "B"],
  "guard": ["supplier_invoice_duplicate_payment", "invoice_duplicate_payment", "accounting_method_mid_year", "transaction_duplicate", "x"],
  "capability_key": ["package:payroll", "package:assets", "package:nope", "ai", "data:contribution", "data:pooling", None],
  "source": ["company", "suggestion", None],
  "enabled": [True, False],
  "is_ignored": [True, False, None],
  "paused": [True, False, None],
  "state": ["connecting", "needs_setup", "active", "disconnected", "future", None],
  "revoked_reason": [None, "revoked", "superseded", "archived"],
  "operation_type": ["create_supplier_invoice_from_inbox", "categorize_transaction", None],
  "scope": ["supplier_invoice", "booking_review", None],
  "superseded_annual_report_version_ids": [None, [], ["v1"]],
  "voided_signature_request_ids": [None, ["s1", "s2"]],
  "status": ["draft", "posted", "reversed", None],
  "journal_entry_id": [None, *IDS[:3], "entry-9"],
  "reversed_by_id": [None, *IDS[:3], "entry-9"],
  "locked_at": [None, *TIMES[:2]],
  "closed_at": [None, *TIMES[:2]],
  "revoked_at": [None, TIMES[0]],
  "valid_from": [None, *TIMES],
}

BASE_ACTIONS = ["INSERT", "UPDATE", "DELETE", "COMMIT", "REVERSE", "LOCK_PERIOD", "CLOSE_PERIOD", "RESET_SNAPSHOT", "COMMITTED_AT_OVERRIDE"]
GLOBAL_ACTIONS = ["SECURITY_EVENT", "INTEGRITY_FAILURE", "RETENTION_BLOCK", "GUARD_BYPASSED", "DOCUMENT_DELETE_BLOCKED"]
ACTOR_TYPES = ["user", "user", "api_key", "mcp_oauth", "cron", "agent_chat", "system", "service_account", None, "robot"]
YEAR = "RÅ 2025 (2025-01-01 to 2025-12-31)"
DESCRIPTIONS = [
  *(None, "", f"Period unlocked: {YEAR}", f"Period marked as closed in previous system: {YEAR}"),
  *(f"Period reopened, previous-system close undone: {YEAR}", f"Fiscal year reopened by the owner: {YEAR}. The owner confirmed it."),
  *("Fiscal year reopened by the owner: utan datum", "Locked fiscal period"),
]


def field_keys(source: str, name: str) -> list[str]:
  body = source.split(f"const {name}: Record<string, string> = {{", 1)[1].split("\n}", 1)[0]
  return re.findall(r"^  (\w+):", body, re.MULTILINE)


class Rows:
  def __init__(self, accounted: Path, seed: int) -> None:
    source = (accounted / SOURCE).read_text()
    self.tables = re.findall(r"'(\w+)'", re.sub(r"//.*", "", source.split("export const AUDITED_TABLES = [", 1)[1].split("]", 1)[0]))
    self.keys = {
      table: [*TABLE_KEYS.get(table, ["name"]), *(field_keys(source, FIELD_LISTS[table]) if table in FIELD_LISTS else [])]
      for table in [*self.tables, "salary_payroll_config"]
    }
    self.pick = random.Random(seed)
    self.number = 0

  def id(self, prefix: str) -> str:
    self.number += 1
    return f"{prefix}-{self.number}"

  def time(self) -> str:
    """A moment around 2026, most of them inside it, some shared."""
    r = self.pick
    if r.random() < 0.3:
      return r.choice(TIMES)
    day = f"{r.choice([2025, 2026, 2026, 2026, 2027])}-{r.randint(1, 12):02d}-{r.randint(1, 28):02d}"
    return f"{day}T{r.randint(0, 23):02d}:{r.randint(0, 59):02d}:{r.randint(0, 59):02d}.{r.randint(0, 999999):06d}+00:00"

  def value(self, key: str) -> Any:
    r = self.pick
    if key in SHAPED:
      return r.choice(SHAPED[key])
    if key in CONTAINER_KEYS:
      return r.choice(CONTAINERS)
    return r.choice(CODES) if r.random() < 0.4 else r.choice(SCALARS)

  def state(self, table: str) -> dict[str, Any] | None:
    r = self.pick
    if r.random() < 0.06:
      return None
    keys = self.keys.get(table, ["name", "status"])
    return {key: self.value(key) for key in keys if r.random() < 0.7}

  def changed(self, table: str, state: dict[str, Any] | None) -> dict[str, Any] | None:
    r = self.pick
    if state is None or r.random() < 0.08:
      return self.state(table)
    after = dict(state)
    for key in r.sample(sorted(after), min(len(after), r.randint(0, 5))):
      after[key] = self.value(key)
    return after

  def actor(self) -> dict[str, Any]:
    r = self.pick
    return {"actor_type": r.choice(ACTOR_TYPES), "actor_label": r.choice([None, "Zapier", "Claude (Anthropic)", "cron.lock", "MCP-klient (OAuth)", ""])}

  def audit(self, table: str | None = None, action: str | None = None) -> dict[str, Any]:
    r = self.pick
    table = table or r.choice([*self.tables, "webhooks"])
    usual = {
      "journal_entries": BASE_ACTIONS,
      "fiscal_periods": ["INSERT", "UPDATE", "UPDATE", "UPDATE", "DELETE", "LOCK_PERIOD", "CLOSE_PERIOD"],
      "sie_import_chunks": ["COMMIT", "INSERT"],
    }.get(table, ["INSERT", "UPDATE", "UPDATE", "UPDATE", "DELETE"])
    action = action or r.choice(usual if r.random() < 0.88 else GLOBAL_ACTIONS)
    old = self.state(table)
    new = {key: self.value(key) for key in GUARD_KEYS if r.random() < 0.9} if action == "GUARD_BYPASSED" else self.changed(table, old)
    if table == "fiscal_periods" and r.random() < 0.6:
      whole = {"id": "fp", "name": "RÅ 2025"}
      old, new = ({**(state or {}), **whole} for state in (old, new))
    return {
      "id": self.id("audit"),
      "user_id": r.choice([None, "user-1", "user-2"]),
      "company_id": "company-1",
      "action": action,
      "table_name": table,
      "record_id": r.choice([None, *IDS[:3], "12345678-rest"]),
      "actor_id": r.choice([None, "user-1"]),
      **self.actor(),
      "old_state": None if action == "INSERT" else old,
      "new_state": None if action == "DELETE" and r.random() < 0.6 else new,
      "description": r.choice(DESCRIPTIONS),
      "created_at": self.time(),
    }

  def decision_pair(self) -> list[dict[str, Any]]:
    """A period change's trigger row and the decision row that repeats some of its values, sometimes too late or about another lock."""
    r = self.pick
    trigger = self.audit("fiscal_periods", r.choice(["UPDATE", "UPDATE", "LOCK_PERIOD"]))
    whole = {"id": "fp", "name": "RÅ 2025", "period_start": "2025-01-01", "period_end": "2025-12-31"}
    shut = {"is_closed": r.choice([True, False]), "closed_at": TIMES[0], "locked_at": r.choice(TIMES[:2]), "closed_externally": r.choice([True, False])}
    opened = {"is_closed": False, "closed_at": None, "locked_at": None, "closed_externally": False}
    before, after = (opened, shut) if trigger["action"] == "LOCK_PERIOD" else (shut, opened)
    kept = r.sample(sorted(shut), r.randint(1, 4))
    second = r.choice([0, 0, 1, 29, 31])
    trigger |= {"old_state": {**whole, **before}, "new_state": {**whole, **after}, "record_id": "entry-1", "created_at": "2026-03-10T10:00:00.000+00:00"}
    decision = self.audit("fiscal_periods", "UPDATE") | {
      "record_id": "entry-1",
      "created_at": f"2026-03-10T10:00:{second:02d}.040+00:00",
      "old_state": {k: before[k] for k in kept},
      "new_state": {k: after[k] for k in kept} | r.choice([{}, {"resumed": True}, {"locked_at": "2020-01-01T00:00:00Z"}]),
      "description": r.choice(DESCRIPTIONS[2:6]),
    }
    return [trigger, decision]

  def entry(self, number: int) -> dict[str, Any]:
    r = self.pick
    return {
      "id": f"entry-{number}",
      "voucher_series": r.choice(["A", "B", None]),
      "voucher_number": r.choice([number, None]) if r.random() < 0.1 else number,
      "entry_date": "2026-03-09",
      "description": r.choice(WORDS[1:]),
      "source_type": r.choice(["manual", "import", "storno", "year_end", "correction", None, "future_type"]),
      "status": r.choice(["posted", "posted", "posted", "reversed", "draft"]),
      "committed_at": self.time(),
      "user_id": r.choice(["user-1", "user-2", None]),
      "committed_actor_type": r.choice(ACTOR_TYPES),
      "committed_actor_label": r.choice([None, "Zapier"]),
      "commit_method": r.choice(["user_accept", "migration", "api_key", "agent", None, "future"]),
      "reverses_id": r.choice([None, None, "entry-1"]),
      "correction_of_id": r.choice([None, None, "entry-1"]),
      "import_batch_id": None,
      "committed_auth_role": r.choice([None, "authenticated", "service_role", "anon", "postgres"]),
      "committed_auth_uid": r.choice([None, "user-2"]),
    }

  def rattelse(self) -> dict[str, Any]:
    r = self.pick
    lines: list[Any] = [None, [], [{"account_number": "6540", "debit_amount": 1200, "credit_amount": 0}, {"account_number": None, "credit_amount": 0.5}, "x"]]
    return {
      "id": self.id("rattelse"),
      "journal_entry_id": r.choice([*IDS[:3], "missing"]),
      "rattelse_type": r.choice(["lines", "metadata"]),
      "old_description": r.choice([None, "Hyra"]),
      "new_description": r.choice([None, "Hyra mars"]),
      "old_entry_date": r.choice([None, "2026-03-01"]),
      "new_entry_date": r.choice([None, "2026-03-02"]),
      "struck_lines": r.choice(lines),
      "added_lines": r.choice(lines),
      "actor": r.choice([None, "user-1", "user-3"]),
      "created_at": self.time(),
      "source": r.choice(["fortknox", "sie_import"]),
      "external_signature": r.choice([None, "EL"]),
      **self.actor(),
    }

  def sie(self) -> dict[str, Any]:
    r = self.pick
    kind = r.choice(["import", "import", "duplicate_repair"])
    states = [None, "undone", "undone", "running", "failed", "undoing", "completed"]
    state = r.choice(states[1:] + ["completed"] * 2 if kind == "duplicate_repair" else states)
    gap = [{"gap_start": 1, "gap_end": 7}, {"gap_start": 9, "gap_end": 9}, {"gap_start": "x", "gap_end": 9}]
    plan = {
      "series": r.choice(["A", None]),
      "mode": r.choice(["renumber", "gap_explanations"]),
      "removed_numbers": r.choice([None, [{"from": 1, "to": 800}, {"from": 900, "to": 900}, {"from": None}]]),
      "renumbered": r.choice([0, 558, None]),
      "renumbered_from": r.choice([None, {"from": 801, "to": 1358}]),
      "renumbered_to": {"from": 1, "to": 558},
      "gap_explanations": r.choice([[], gap, None]),
    }
    removal = {
      "removed_at": r.choice([None, "2027-03-02T09:00:00.000+00:00", "2026-05-02T09:00:00.000+00:00"]),
      "fiscal_period": r.choice([None, {"id": "period-1"}, {"id": "period-0"}]),
      "removed": r.choice([None, {"imported_verifikat": 400, "stornos": 400}]),
      "reason": r.choice([None, "Ofullständig."]),
      "actor_label": "Support: Anna",
      "series": r.choice([None, [plan], [plan, plan]]),
    }
    stopped = {"repairOutcome": r.choice(["stopped", "stopped", "done", 3]), "stoppedAt": r.choice([None, "2026-02-09T16:00:00.123456+00:00"])}
    return {
      "id": self.id("sie"),
      "user_id": "user-3",
      "filename": "bokio.se",
      "sie_type": r.choice([4, 1, None]),
      "fiscal_year_start": r.choice([None, "2025-01-01"]),
      "fiscal_year_end": "2025-12-31",
      "accounts_count": r.choice([None, 120]),
      "transactions_count": r.choice([None, 900]),
      "status": r.choice(["completed", "undone", "failed", "replaced", "pending"]),
      "error_message": r.choice([None, "Obalans " * 20]),
      "imported_at": r.choice([None, self.time()]),
      "created_at": self.time(),
      "replaced_at": r.choice([None, self.time()]),
      "job_state": state,
      "job_kind": kind,
      "job_phase": r.choice(["vouchers", "undo"]),
      "execution_actor_id": r.choice([None, "user-2"]),
      "undo_actor_type": r.choice([None, "api_key"]),
      "undo_actor_label": r.choice([None, "SIE undo: nyckel"]),
      "job_result": r.choice([None, "text", *[stopped if kind == "duplicate_repair" else {"support_removal": removal}] * 4]),
      "undone_at": r.choice([None, self.time()]),
    }

  def decision(self, operation_ids: list[str]) -> dict[str, Any]:
    r = self.pick
    kind = r.choice(["bank_line", "bank_line", "inbox_item", "operation"])
    offered = [
      {
        "source": source,
        "source_id": self.id("src"),
        "rank": rank,
        "proposal": r.choice(
          [
            {"booking": {"kind": "account", "account": "5410", "vat_treatment": "standard_25"}, "debit_account": "5410", "credit_account": "1930"},
            {"operation_type": "create_voucher", "risk_level": "medium"},
            {"fields": {"total": 100}},
            None,
          ]
        ),
        "confidence": r.choice([None, 0.92, 0.645, 0.005, 1]),
        "model": r.choice([None, "claude-x"]),
        "prompt_sha256": None,
        "matches_final": r.choice([True, False]),
      }
      for rank, source in enumerate(r.sample(["rule", "assistant", "extraction", "pending_operation"], r.randint(0, 3)))
    ]
    grant = "grant.1;grant_id=55555555-5555-4555-8555-555555555555;grant_version=2"
    checks = [
      {"id": "duplicate", "result": "warn", "detail": "force"},
      {"id": "period_lock", "result": "fail", "detail": None},
      {"id": "nytt", "result": "pass"},
    ]
    final = {
      "journal_entry_id": r.choice([*IDS[:3], "entry-9", None, ""]),
      "account": r.choice(["5410", None]),
      "changed_fields": r.choice([None, [], ["total", "okänt"]]),
    }
    acted = r.randrange(len(offered)) if offered and r.random() < 0.8 else None
    door = "staged-approval.1;approver=credential;unattended_limit=none;door="
    return {
      "id": self.id("sl"),
      "kind": kind,
      "transaction_id": "tx-1" if kind == "bank_line" else None,
      "inbox_item_id": "in-1" if kind == "inbox_item" else None,
      "document_id": None,
      "suggestions": offered,
      "acted_on": acted,
      "final": r.choice([final, final, final, None]),
      "outcome": r.choice(["accepted", "changed"]) if acted is not None else r.choice(["manual", "dismissed"]),
      "actor_type": r.choice(["user", "api_key", "mcp_oauth", "service_account", "cron", "agent_chat"]),
      "resolved_by": r.choice(["user-1", "user-2", None]),
      "created_at": r.choice(["2026-03-10T09:30:01.000Z", self.time()]),
      "rule_version": r.choice([None, "bank-proposals.1+a38016f12abc"]),
      "policy_version": r.choice([None, grant, f"{door}mcp_view", f"{door}mcp_chat", f"{door}web", "direct-booking.1"]),
      "input_hash": None,
      "checks": r.choice([None, [], checks]),
      "confidence_band": r.choice([None, "review", "direct"]),
      "pending_operation_id": r.choice(operation_ids) if kind == "operation" or r.random() < 0.3 else None,
      "agent_reason": r.choice([None, "Clas Ohlson every month."]),
    }

  def operation(self, entry_id: str | None = None) -> dict[str, Any]:
    r = self.pick
    return {
      "id": self.id("op"),
      "operation_type": "create_voucher",
      "actor_type": r.choice(["user", "api_key", "mcp_oauth", "service_account", "agent_chat"]),
      "actor_id": "key-1",
      "actor_label": r.choice(["Claude (Anthropic)", None, "Nattlig synk"]),
      "risk_level": "low",
      "agent_metadata": r.choice([None, {"model": "claude-y"}]),
      "created_at": self.time(),
      "resolved_at": self.time(),
      "journal_entry_id": entry_id,
      "registration_journal_entry_id": None,
    }

  def year(self) -> dict[str, Any]:
    """One company's rows from every source, embedded relations flat."""
    r = self.pick
    entries = [self.entry(n) for n in range(1, r.randint(3, 9))]
    operations = [self.operation() for _ in range(3)]
    burst = [
      self.audit("chart_of_accounts", "INSERT")
      | {
        "created_at": f"2026-02-01T08:00:{n:02d}+00:00",
        "new_state": {"account_number": str(4000 + n), "account_name": "K"},
        "user_id": "user-1",
        "actor_type": "user",
        "actor_label": None,
      }
      for n in range(r.choice([0, 9, 12]))
    ]
    ignored = [
      self.audit("skattekonto_transactions", "UPDATE")
      | {
        "created_at": f"2026-02-02T08:00:{n:02d}+00:00",
        "old_state": {"is_ignored": False, "transaktionstext": f"H{n % 7}"},
        "new_state": {"is_ignored": True, "transaktionstext": f"H{n % 7}"},
        "user_id": "user-1",
        "actor_type": "user",
        "actor_label": None,
      }
      for n in range(r.choice([0, 9, 11]))
    ]
    invoice = lambda: r.choice([None, "1042"])  # noqa: E731
    cases = [
      {
        "id": f"case-{n}",
        "submission_status": r.choice(["registered", "submitted", "failed"]),
        "opened_by": "user-1",
        "opened_at": self.time(),
        "closed_at": r.choice([None, self.time()]),
        "close_reason": r.choice([None, "paid", "future"]),
        "provider_case_number": r.choice([None, "205506"]),
        "invoice_number": invoice(),
      }
      for n in range(3)
    ]
    return {
      "entries": entries,
      "audit": [*(self.audit() for _ in range(r.randint(10, 40))), *self.decision_pair(), *burst, *ignored],
      "rattelse": [self.rattelse() for _ in range(r.randint(0, 5))],
      "decisions": {
        "rows": [self.decision([op["id"] for op in operations] + ["op-gone"]) for _ in range(r.randint(0, 9))],
        "entries": [
          {k: e[k] for k in ("id", "voucher_series", "voucher_number", "status", "committed_actor_type", "committed_actor_label", "commit_method")}
          for e in entries
        ],
        "operations": operations,
        "legacy_by_entry": [self.operation("entry-1"), self.operation("entry-1")],
        "legacy_by_registration": [{**self.operation(), "registration_journal_entry_id": "entry-2"}],
      },
      "sponsors": [{"id": op["id"], "user_id": f"user-{n}"} for n, op in enumerate(operations) if n],
      "linked": [
        {"id": "entry-2", "voucher_series": "L", "voucher_number": 3, "source_type": "system", "source_id": "entry-1"},
        {"id": "entry-3", "voucher_series": "L", "voucher_number": None, "source_type": "manual", "source_id": None},
      ],
      "resets": [
        {
          "id": self.id("reset"),
          "source_company_id": r.choice(["company-1", "company-0"]),
          "replacement_company_id": "company-1",
          "actor_id": r.choice(["user-1", None]),
          "reason": r.choice([None, "Fel fil"]),
          "source_counts": r.choice([None, {"journal_entries": 12, "2": 3, "x": "n"}, []]),
          "created_at": self.time(),
        }
        for _ in range(2)
      ],
      "sie_imports": [self.sie() for _ in range(r.randint(2, 7))],
      "bank_file_imports": [
        {
          "id": self.id("bank"),
          "user_id": "user-1",
          "filename": "seb.csv",
          "file_format": r.choice(["seb", ""]),
          "transaction_count": r.choice([None, 0, 40]),
          "imported_count": r.choice([None, 38]),
          "duplicate_count": r.choice([None, 0, 2]),
          "status": r.choice(["completed", "failed"]),
          "error_message": r.choice([None, "Trasig fil"]),
          "date_from": r.choice([None, "2026-01-01"]),
          "date_to": "2026-01-31",
          "created_at": self.time(),
        }
        for _ in range(2)
      ],
      "releases": [
        {"version": self.id("v"), "source": r.choice(["runtime", "backfill"]), "first_seen_at": at}
        for at in sorted(f"2026-07-1{r.randint(0, 3)}T{r.randint(18, 23)}:15:00.000Z" for _ in range(r.randint(0, 5)))
      ],
      "global_audit": [
        self.audit("salary_payroll_config", r.choice(["INSERT", "UPDATE", "DELETE"]))
        | {
          "company_id": None,
          "created_at": "2026-04-01T00:00:00+00:00",
          "old_state": {"config_year": 2026, "b": 1, "a": 0.3142, "Ö": "x"},
          "new_state": {"config_year": r.choice([2026, None]), "b": 2, "a": 0.3097, "c": None},
        }
      ],
      "facts": [
        {
          "id": self.id("fact"),
          "predicate": r.choice(["vat_period", "accounting_method", "loan_principal", "okänt", "company_form"]),
          "value_text": "kvartal",
          "sys_from": self.time(),
          "sys_to": r.choice([None, self.time()]),
          "rank": r.choice(["normal", "deprecated"]),
          "deprecation_reason": r.choice([None, "fel sida"]),
          "supersedes_id": r.choice([None, "fact-0"]),
          "source_kind": r.choice(["extraction", "agent", "user", "future"]),
          "approved_by_user_id": r.choice([None, "user-2"]),
          "rationale": r.choice([None, "", "Beslutet säger kvartal."]),
        }
        for _ in range(3)
      ],
      "activities": [
        {
          "id": self.id("act"),
          "schema_type": r.choice(["agreement.loan", None]),
          "schema_version": r.choice([1, 2, None]),
          "model_ids": r.choice([None, [], ["sonnet", "haiku"]]),
          "started_at": self.time(),
          "agent_name": r.choice([None, "arkiv.extract"]),
          "agent_version": r.choice(["1", "2", None]),
        }
        for _ in range(5)
      ],
      "collection_cases": cases,
      "collection_decisions": [
        {
          "id": self.id("cd"),
          "case_id": r.choice(["case-0", "case-1", "case-x"]),
          "occurred_at": "2026-03-20T10:00:00+00:00",
          "label": r.choice(["pause", "withdraw", "future"]),
          "actor_user_id": r.choice(["user-1", None]),
          "raw": r.choice(
            [
              None,
              {"action": "approve_step", "channel": "agent", "bank_checked_at": "2026", "bank_attested": True, "dismissed_transaction_ids": ["a", "b"]},
              {"until": "2026-03-31", "withdraw_fee_acknowledged": True},
            ]
          ),
        }
        for _ in range(3)
      ],
      "params": r.choice([{}, {}, {"fromDate": "2026-03-01", "toDate": "2026-03-31"}, {"categories": ["verifikation", "import"]}, {"fromDate": "2026-02-01"}]),
    }
