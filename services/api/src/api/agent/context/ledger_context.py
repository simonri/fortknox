"""The booking patterns derived from a company's ledger (port of src/lib/agent-context/ledger-context.ts): the MCP resource
Accounted://ledger/context, its digest in the agent briefing, and GET /agent/knowledge. Every number is computed from the ledger
(api.agent.ledger_context.get_ledger_usage_stats); a model never derives one."""

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import ledger_context as ledger_stats
from api.bookkeeping.bank_leg import mapping_rule_account
from api.bookkeeping.counterparty_templates import mapping_pattern_names_counterparty, read_switched_off_rules_by_name
from api.bookkeeping.mapping_engine import AUTO_LEARNED_MAPPING_SOURCE, mapping_rules_beside_switched_off, reads_auto_learned_mapping_rules
from api.common.dates import add_months_iso, today_iso_stockholm
from api.common.js_json import to_js_value, utf16_sort_key
from api.common.logger import create_logger
from api.money import js_math_round, round_ore_double
from api.reconciliation import db

log = create_logger("ledger-context")

# Patterns below this dominant share are noise: an agent should ask rather than follow.
_DOMINANT_SHARE_FLOOR: Final = 0.7
_WINDOW_MONTHS: Final = 12

# An imported counterparty needs this many verifikat before it is a pattern. A bank-row pattern carries a person's or an agent's
# categorization; an imported one is only the old system's text and lines, and a single one predicts the next account clearly
# worse than two or more do.
_MIN_IMPORTED_VOUCHERS: Final = 2

# Hard caps keeping the serialized payload under its 12 KB budget even on dense tenants (the statistics answer up to 20/25/15).
_MAX_COUNTERPARTY_PATTERNS: Final = 15
_MAX_SUPPLIER_PATTERNS: Final = 10
_MAX_EXPLICIT_RULES: Final = 15


def _share(agree: int, seen: int) -> float:
  return round_ore_double(agree / seen) if seen > 0 else 0


def _evidence(seen: int, agree: int, share: float, last_booked: str) -> dict[str, Any]:
  """The counts behind a pattern. Agents read a bare 0.96 as safety, not frequency, so the raw numbers go with it."""
  return {"seen_12m": seen, "agree": agree, "share": share, "last_booked": last_booked}


async def _explicit_rules(session: AsyncSession, company_id: UUID | str, *, auto_learned: bool) -> list[dict[str, Any]]:
  """The company's explicit rules: authoritative, listed apart from the observed patterns (instruction, not observation).
  `auto_learned` says whether the rows a booking wrote are part of the read; without them it is the rules a person described."""
  params = {"company_id": str(company_id), **({} if auto_learned else {"learned": AUTO_LEARNED_MAPPING_SOURCE})}
  return await db.rows(
    session,
    f"""
    SELECT rule_name, merchant_pattern, description_pattern, debit_account, credit_account, vat_treatment, company_id, source
      FROM mapping_rules WHERE company_id = CAST(:company_id AS uuid) AND is_active {"" if auto_learned else "AND source <> :learned"}
     ORDER BY priority LIMIT 25
    """,
    params,
  )


def explicit_rules_from(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """explicitRulesFrom: the explicit rules in the rows, as the bookkeeping profile lists them and the briefing sends them. A rule on
  a text that names no one ("INSÄTTNING") is never applied by the mapping engine, so it is no instruction; a rule that matches
  nothing is left out too."""
  rules = []
  for row in rows:
    merchant, description = row.get("merchant_pattern"), row.get("description_pattern")
    match = merchant if merchant is not None else description
    if not match or (merchant and not mapping_pattern_names_counterparty(merchant)):
      continue
    rules.append(
      {
        "rule_name": row["rule_name"],
        "match": match,
        "account_number": mapping_rule_account(row),
        "vat_treatment": row["vat_treatment"],
        "source": "mapping_rule",
      }
    )
  return rules[:_MAX_EXPLICIT_RULES]


async def read_written_rules(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """readWrittenRules: the rules the company set itself, without the rows a booking learned, whether or not those are read
  elsewhere. Raises when the read fails: an empty list would claim the company has no rules."""
  try:
    async with session.begin_nested():
      rows = await _explicit_rules(session, company_id, auto_learned=False)
  except SQLAlchemyError as error:
    raise RuntimeError(f"written rules read failed: {error}") from error
  return explicit_rules_from(rows)


def voucher_series_in_use(rows: Iterable[Mapping[str, Any]]) -> list[str]:
  """voucherSeriesInUse: the voucher series the company has numbered in (voucher_sequences rows), each once, in order."""
  return sorted({row["voucher_series"] for row in rows}, key=utf16_sort_key)


async def _read[T](session: AsyncSession, label: str, run: Callable[[], Awaitable[T]]) -> T:
  """A read that fails loud: a failed read told as [] would claim the company has no rules."""
  try:
    async with session.begin_nested():
      return await run()
  except SQLAlchemyError as error:
    raise RuntimeError(f"{label}: {error}") from error


async def _switched_off_rules(session: AsyncSession, company_id: UUID | str) -> dict[str, list[dict[str, Any]]]:
  """The switched-off counterparty rules by name, where the learned rows are read. A failed read lists the learned rows as
  stored."""
  if not reads_auto_learned_mapping_rules(company_id):
    return {}
  try:
    async with session.begin_nested():
      return await read_switched_off_rules_by_name(session, company_id)
  except Exception as error:
    log.warn("switched-off counterparty rules read failed; learned rules are listed as stored", {"companyId": str(company_id), "error": str(error)})
    return {}


def _bank_row_patterns(stats: Mapping[str, Any], templates: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The patterns of the bank rows booked here. A learned counterparty template adds the VAT treatment the journal side cannot
  show, and its account."""
  patterns: list[dict[str, Any]] = []
  for p in stats.get("counterparty_patterns") or []:
    if len(patterns) >= _MAX_COUNTERPARTY_PATTERNS:
      break
    if not p["dominant_category"]:
      continue
    share = _share(p["dominant_category_count"], p["occurrences"])
    if share < _DOMINANT_SHARE_FLOOR:
      continue
    template = templates.get(p["counterparty_key"])
    account = template["debit_account"] if template else None
    patterns.append(
      {
        "counterparty": p["counterparty"],
        "dominant": {
          "category": p["dominant_category"],
          "account_number": p["dominant_account_number"] if account is None else account,
          "vat_treatment": template["vat_treatment"] if template else None,
        },
        "evidence": _evidence(p["occurrences"], p["dominant_category_count"], share, p["last_booked"]),
        "source": "template" if template else "history",
      }
    )
  return patterns


def _imported_patterns(stats: Mapping[str, Any], free_slots: int) -> tuple[list[dict[str, Any]], list[str]]:
  """Imported verifikat fill the slots the bank rows leave: the bookings made here are the newer practice, and a counterparty whose
  bank rows were categorized (even mixed, below the floor) is never overridden by the previous system's history. Also the VAT
  treatments of every imported pattern, which join the observed profile."""
  bank_keys = {p["counterparty_key"] for p in stats.get("counterparty_patterns") or [] if p["dominant_category"]}
  patterns: list[dict[str, Any]] = []
  treatments: list[str] = []
  for p in stats.get("imported_counterparty_patterns") or []:
    if p["vouchers"] < _MIN_IMPORTED_VOUCHERS or not p["dominant_account_number"]:
      continue
    share = _share(p["dominant_account_count"], p["vouchers"])
    if share < _DOMINANT_SHARE_FLOOR:
      continue
    vat_holds = p["vat_treatment"] and _share(p["vat_treatment_count"], p["dominant_account_count"]) >= _DOMINANT_SHARE_FLOOR
    vat_treatment = p["vat_treatment"] if vat_holds else None
    if vat_treatment:
      treatments.append(vat_treatment)
    if p["counterparty_key"] in bank_keys or len(patterns) >= free_slots:
      continue
    patterns.append(
      {
        "counterparty": p["counterparty"],
        # The previous system had no categories.
        "dominant": {"category": None, "account_number": p["dominant_account_number"], "vat_treatment": vat_treatment},
        "evidence": _evidence(p["vouchers"], p["dominant_account_count"], share, p["last_booked"]),
        "source": "imported_vouchers",
        # 'payable' or 'receivable': the history ran through leverantörs- or kundreskontra, so a bank payment settles the open
        # invoice instead of booking the account.
        "settled_via": p["settled_via"],
      }
    )
  return patterns, treatments


def _supplier_patterns(stats: Mapping[str, Any]) -> list[dict[str, Any]]:
  patterns: list[dict[str, Any]] = []
  for s in stats.get("supplier_patterns") or []:
    if len(patterns) >= _MAX_SUPPLIER_PATTERNS:
      break
    if not s["dominant_account_number"]:
      continue
    share = _share(s["dominant_account_count"], s["invoices"])
    if share < _DOMINANT_SHARE_FLOOR:
      continue
    patterns.append(
      {
        "supplier": s["supplier"],
        "dominant": {"account_number": s["dominant_account_number"], "vat_treatment": s["vat_treatment"]},
        "evidence": _evidence(s["invoices"], s["dominant_account_count"], share, s["last_invoice"]),
        "source": "supplier_invoices",
      }
    )
  return patterns


async def build_ledger_context(session: AsyncSession, company_id: UUID | str, now: datetime | None = None) -> dict[str, Any]:
  """buildLedgerContext: {meta, account_usage, counterparty_patterns, supplier_patterns, explicit_rules, vat_profile, conventions}
  of the twelve months that end on the Swedish calendar day. Raises when a read fails."""
  now = now or datetime.now(UTC)
  today = today_iso_stockholm(now)
  from_iso = add_months_iso(today, -_WINDOW_MONTHS)
  from_date = date.fromisoformat(from_iso)
  company = {"company_id": str(company_id)}

  async def secondary(label: str, sql: str, **params: Any) -> list[dict[str, Any]]:
    return await _read(session, f"ledger context read failed ({label})", lambda: db.rows(session, sql, {**company, **params}))

  stats = await _read(session, "ledger usage stats failed", lambda: ledger_stats.get_ledger_usage_stats(session, company_id, from_date))
  settings_rows = await secondary(
    "company_settings", "SELECT vat_registered, moms_period, accounting_method FROM company_settings WHERE company_id = CAST(:company_id AS uuid)"
  )
  # Without the learned rows where no reader takes them: they are no instruction to the agent there.
  rule_rows = await _read(
    session,
    "ledger context read failed (mapping_rules)",
    lambda: _explicit_rules(session, company_id, auto_learned=reads_auto_learned_mapping_rules(company_id)),
  )
  # counterparty_name is stored normalized, as the statistics' counterparty_key is, so the two join exactly.
  template_rows = await secondary(
    "categorization_templates",
    """
    SELECT counterparty_name, debit_account, vat_treatment FROM categorization_templates WHERE company_id = CAST(:company_id AS uuid) AND is_active
     ORDER BY occurrence_count DESC LIMIT 50
    """,
  )
  entries = await secondary(
    "journal_entries count",
    "SELECT count(*) AS count FROM journal_entries WHERE company_id = CAST(:company_id AS uuid) AND status = 'posted' AND entry_date >= :from_date",
    from_date=from_date,
  )
  series_rows = await secondary("voucher_sequences", "SELECT voucher_series FROM voucher_sequences WHERE company_id = CAST(:company_id AS uuid)")
  salary_runs = await secondary(
    "salary_runs count",
    "SELECT count(*) AS count FROM salary_runs WHERE company_id = CAST(:company_id AS uuid) AND payment_date >= :from_date",
    from_date=from_date,
  )
  switched_off = await _switched_off_rules(session, company_id)

  settings = settings_rows[0] if settings_rows else {}
  counterparty_patterns = _bank_row_patterns(stats, {t["counterparty_name"]: t for t in template_rows})
  imported, imported_treatments = _imported_patterns(stats, _MAX_COUNTERPARTY_PATTERNS - len(counterparty_patterns))
  treatments: Sequence[str] = stats.get("vat_treatments_used") or []
  lag = stats.get("median_booking_lag_days")
  return {
    "meta": {
      "computed_at": to_js_value(now),
      "window": {"from": from_iso, "to": today},
      "coverage": {"posted_entries_window": entries[0]["count"]},
    },
    "account_usage": [
      {"account_number": a["account_number"], "account_name": a["account_name"], "postings_12m": a["postings"], "last_used": a["last_used"]}
      for a in stats.get("account_usage") or []
    ],
    "counterparty_patterns": [*counterparty_patterns, *imported],
    "supplier_patterns": _supplier_patterns(stats),
    # A learned row whose counterparty rule the company switched off is no instruction either.
    "explicit_rules": explicit_rules_from(mapping_rules_beside_switched_off(rule_rows, switched_off)),
    "vat_profile": {
      "registered": bool(settings.get("vat_registered")),
      "moms_period": settings.get("moms_period"),
      "treatments_used_12m": [*treatments, *sorted(set(imported_treatments) - set(treatments))],
    },
    "conventions": {
      "accounting_method": settings.get("accounting_method"),
      "voucher_series_in_use": voucher_series_in_use(series_rows),
      "salary_run_active": salary_runs[0]["count"] > 0,
      "typical_booking_lag_days": None if lag is None else int(js_math_round(float(lag))),
    },
  }


def build_ledger_digest(context: Mapping[str, Any]) -> dict[str, Any]:
  """buildLedgerDigest: the ledger_context stanza of the agent briefing, the top patterns with their basis and VAT, so an agent can
  weigh bank rows against imported verifikat without reading the full resource."""

  def evidence(pattern: Mapping[str, Any]) -> dict[str, Any]:
    return {key: pattern["evidence"][key] for key in ("seen_12m", "agree", "last_booked")}

  return {
    "resource_uri": "Accounted://ledger/context",
    "window_from": context["meta"]["window"]["from"],
    "posted_entries_window": context["meta"]["coverage"]["posted_entries_window"],
    "top_counterparty_patterns": [
      {
        "counterparty": p["counterparty"],
        "dominant_category": p["dominant"]["category"],
        "dominant_account_number": p["dominant"]["account_number"],
        "vat_treatment": p["dominant"]["vat_treatment"],
        "source": p["source"],
        **({"settled_via": p["settled_via"]} if p.get("settled_via") else {}),
        "evidence": evidence(p),
      }
      for p in context["counterparty_patterns"][:5]
    ],
    "top_supplier_patterns": [
      {
        "supplier": s["supplier"],
        "dominant_account_number": s["dominant"]["account_number"],
        "vat_treatment": s["dominant"]["vat_treatment"],
        "evidence": evidence(s),
      }
      for s in context["supplier_patterns"][:3]
    ],
  }
