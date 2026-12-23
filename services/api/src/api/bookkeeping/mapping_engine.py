"""The transaction mapping engine (port of lib/bookkeeping/mapping-engine.ts).

evaluate_mapping_rules picks the accounts a bank transaction books to, in this order: an own-account transfer (IBAN
match against the company's cash accounts), the company's and the system's mapping_rules by priority (a matched rule
borrows the learned dimensions of the counterparty template that books the same business account), the counterparty
templates, the static booking templates, and the uncategorized default. A company in BOOKING_PRECEDENT_COMPANY_IDS
neither writes nor reads its auto-learned rows, and a counterparty rule the company switched off silences the
auto-learned row of the same booking. The result's bank leg is settled on the row's own ledger, and a reverse-charge set
on its cost account with the company's chart.

The TS's try/catch around reads that may fail (the transfer detector, the counterparty matcher, the learned-rule
inserts) needs a savepoint here: a failed statement would otherwise abort the caller's whole transaction.
"""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as currency
from api.bookkeeping import booking_templates, counterparty_templates
from api.bookkeeping.bank_leg import bank_side_of, pair_learned_on_money_in, settle_bank_leg
from api.bookkeeping.chart_vat_treatments import ChartVatTreatmentsLoader, chart_vat_treatments_loader
from api.bookkeeping.own_account_detector import detect_own_account_transfer
from api.bookkeeping.rc_basis_reconcile import reconcile_rc_basis_with_chart
from api.bookkeeping.vat_entries import DEFAULT_REVERSE_CHARGE_KIND, generate_input_vat_line, generate_reverse_charge_purchase_lines
from api.bookkeeping.vat_registration import vat_treatment_for_registration
from api.cash_accounts.load_card_ledgers import load_card_ledgers, needs_card_ledgers
from api.common.js_error import error_message
from api.common.js_regex import js_re
from api.common.port_stub import PortStub
from api.common.shared_types import MappingResult, VatJournalLine
from api.common.switches.booking_precedent_switch import is_booking_precedent_enabled
from api.common.zod import js_trim
from api.companies.entity_type import owner_settlement_account
from api.dimensions import service as dimensions
from api.money import from_double, to_double

log = structlog.get_logger("mapping-engine")

# Half of prisbasbelopp per year (the capitalization threshold, IL 18 kap 4 §).
PRISBASBELOPP_HALVES: dict[int, int] = {
  2024: 28650,  # PBB 57,300
  2025: 29400,  # PBB 58,800
  2026: 29600,  # PBB 59,200
  2027: 29800,  # PBB 59,600 (regeringen.se, 2026-09-24)
}
LATEST_KNOWN_YEAR = 2027

CAPITALIZATION_THRESHOLD_YEARS: frozenset[int] = frozenset(PRISBASBELOPP_HALVES)
"""The years with a known threshold; a year missing here silently uses LATEST_KNOWN_YEAR."""


def get_capitalization_threshold(year: int) -> int:
  threshold = PRISBASBELOPP_HALVES.get(year)
  if threshold:
    return threshold
  log.warning(f"No prisbasbelopp for {year}, using {LATEST_KNOWN_YEAR} value")
  return PRISBASBELOPP_HALVES[LATEST_KNOWN_YEAR]


def _transaction_sek(transaction: Mapping[str, Any]) -> float | None:
  """The SEK value of a transaction, or None when it cannot be established: the strict ladder, not resolve_sek_amount
  (no fallback to the raw foreign amount), because it is compared against SEK limits. When no rate is known the caller
  declines instead of guessing."""
  sek = currency.resolve_sek_amount_or_null(transaction["amount"], transaction.get("amount_sek"), transaction.get("currency"), transaction.get("exchange_rate"))
  return None if sek is None else to_double(sek)


AUTO_LEARNED_MAPPING_SOURCE = "auto"
"""The `source` of the row save_user_mapping_rule's plain path writes ("Learned: <merchant>")."""


def is_auto_learned_mapping_rule(rule: Mapping[str, Any]) -> bool:
  """isAutoLearnedMappingRule: a company's auto-learned mapping row, written by the plain path of
  save_user_mapping_rule on a booking, never by a person. A system default (company_id null) is never one, whatever its
  source says; a row a person described (source 'user_description') is not one either."""
  return rule.get("company_id") is not None and rule.get("source") == AUTO_LEARNED_MAPPING_SOURCE


def reads_auto_learned_mapping_rules(company_id: Any) -> bool:
  """readsAutoLearnedMappingRules: whether the company's auto-learned mapping rows are written and read. They are,
  except for a company in BOOKING_PRECEDENT_COMPANY_IDS: there no booking writes one and no reader takes one, while the
  rows already stored stay as they are."""
  return not is_booking_precedent_enabled(str(company_id))


def mapping_rules_read[T: Mapping[str, Any]](company_id: Any, rules: Sequence[T]) -> list[T]:
  """mappingRulesRead: the mapping rules a reader takes for the company, every row it was handed, or those without the
  company's auto-learned rows where they are not read. Every reader of mapping_rules passes here (the proposals,
  evaluate_mapping_rules and the MCP suggestion tool), then reads them beside the company's switched-off counterparty
  rules (mapping_rules_beside_switched_off)."""
  if reads_auto_learned_mapping_rules(company_id):
    return list(rules)
  return [rule for rule in rules if not is_auto_learned_mapping_rule(rule)]


def mapping_rules_beside_switched_off[T: Mapping[str, Any]](rules: list[T], switched_off: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[T]:
  """mappingRulesBesideSwitchedOff: the rules handed in, less each auto-learned row of a counterparty rule the company
  switched off (counterparty_templates.read_switched_off_rules_by_name). The booking that learns a counterparty rule
  writes the auto-learned row from the same merchant text, and the Regler page shows only the counterparty rule, so a
  pause there silences the row too, and resuming it brings the row back.

  The row is that rule's when both hold: its merchant text, or that text's counterparty key, is the rule's key or an
  alias; and it books the same way round (money in or money out), since a rule holds one direction. A row a person
  described and a system default are rules of their own and stand."""
  if not switched_off:
    return rules
  return [rule for rule in rules if not (is_auto_learned_mapping_rule(rule) and _learned_with_switched_off_rule(rule, switched_off))]


def _learned_with_switched_off_rule(rule: Mapping[str, Any], switched_off: Mapping[str, Sequence[Mapping[str, Any]]]) -> bool:
  if not rule.get("merchant_pattern"):
    return False
  merchant = counterparty_templates.mapping_pattern_text(rule["merchant_pattern"])
  money_in = pair_learned_on_money_in(rule)
  names = (js_trim(merchant).lower(), counterparty_templates.normalize_counterparty_name(merchant))
  return any(pair_learned_on_money_in(off) == money_in for name in names for off in switched_off.get(name, ()))


async def evaluate_mapping_rules(
  session: AsyncSession,
  company_id: Any,
  transaction: Mapping[str, Any],
  entity_type: str,
  settlement_account: str | None = None,
  vat_registered: Any = None,
  load_chart: ChartVatTreatmentsLoader | None = None,
) -> MappingResult:
  """evaluateMappingRules: the best mapping for a transaction (see the module docstring for the order).

  A reverse-charge result is settled on its cost account with the company's chart before it is returned, so a caller
  books it as it is. A caller that evaluates many transactions passes one `load_chart` for all of them, so the chart is
  read once; omitted, it is read only when a reverse-charge set needs it."""
  return await reconcile_rc_basis_with_chart(
    await _evaluate_mapping_rules_unsettled(session, company_id, transaction, entity_type, settlement_account, vat_registered),
    load_chart or chart_vat_treatments_loader(session, company_id),
  )


async def _evaluate_mapping_rules_unsettled(
  session: AsyncSession, company_id: Any, transaction: Mapping[str, Any], entity_type: str, settlement_account: str | None, vat_registered: Any
) -> MappingResult:
  bank_account = settlement_account or "1930"

  async def settle(result: MappingResult) -> MappingResult:
    # A proposal whose bank leg is one of the company's card ledgers (a rule or template that still carries the 2890 it
    # was booked on) settles on this row's ledger like a stale 19xx leg. The card ledgers are read only then.
    card_ledgers = await load_card_ledgers(session, company_id) if needs_card_ledgers(result, transaction["amount"], bank_account) else []
    return apply_settlement_account(result, bank_account, transaction["amount"], card_ledgers)

  # Pre-step: an intra-company transfer books both legs between the two ledgers. A "transfer" whose counter leg is
  # the settlement account itself (the bank stamped the account's own IBAN) falls through to normal categorization.
  try:
    async with session.begin_nested():
      transfer = await detect_own_account_transfer(session, company_id, transaction)
    if transfer and transfer["counterLedgerAccount"] != bank_account:
      is_fx = (transaction.get("currency") or "").upper() != (transfer["counterCurrency"] or "").upper()
      return _build_own_account_transfer_result(transaction, bank_account, transfer["counterLedgerAccount"], is_fx)
  except PortStub:
    raise
  except Exception as err:
    log.warning("own-account transfer detection failed", companyId=str(company_id), transactionId=transaction.get("id"), error=error_message(err))

  rules: list[dict[str, Any]] | None
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("SELECT * FROM mapping_rules WHERE is_active = true AND (company_id = CAST(:c AS uuid) OR company_id IS NULL) ORDER BY priority ASC"),
        {"c": str(company_id)},
      )
      # Without the company's auto-learned rows where they are not read.
      rules = mapping_rules_read(company_id, [dict(row) for row in result.mappings()])
  except Exception:
    rules = None

  if rules:
    # Beside the switched-off counterparty rules, read only when an auto-learned row is the first to match. A failed read
    # leaves the rules as read.
    first_match = next((rule for rule in rules if _matches_rule(rule, transaction)), None)
    if first_match is not None and is_auto_learned_mapping_rule(first_match):
      rules = mapping_rules_beside_switched_off(rules, await _switched_off_rules(session, company_id, transaction))
    for rule in rules:
      if _matches_rule(rule, transaction):
        rule_result = _build_result(rule, transaction, entity_type, vat_registered)
        return await settle(await _with_learned_dimensions(session, company_id, transaction, entity_type, rule_result, vat_registered))

  counterparty_result = await _evaluate_counterparty_templates(session, company_id, transaction, entity_type, vat_registered)
  if counterparty_result:
    return await settle(counterparty_result)

  template_result = await _evaluate_template_rules(session, company_id, transaction, entity_type, vat_registered)
  if template_result:
    return await settle(template_result)

  return _get_default_result(transaction, bank_account)


async def _switched_off_rules(session: AsyncSession, company_id: Any, transaction: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
  try:
    async with session.begin_nested():
      return await counterparty_templates.read_switched_off_rules_by_name(session, company_id)
  except Exception as err:
    log.warning(
      "switched-off counterparty rules read failed; learned rows are read as stored",
      companyId=str(company_id),
      transactionId=transaction.get("id"),
      error=error_message(err),
    )
    return {}


async def _evaluate_template_rules(
  session: AsyncSession, company_id: Any, transaction: Mapping[str, Any], entity_type: str, vat_registered: Any
) -> MappingResult | None:
  """The best static booking template at confidence >= 0.3, carrying the auto-match confidence."""
  matches = booking_templates.find_matching_templates(transaction, entity_type)  # type: ignore[arg-type]
  if not matches or to_double(matches[0]["confidence"]) < 0.3:
    return None
  best = matches[0]
  # "Insättning skattekonto" names 1630: it books the company's skattekonto account (2012 for an enskild firma that runs
  # it there, PH 175).
  try:
    skattekonto_account = await booking_templates.template_skattekonto_account_for(session, company_id, best["template"])
  except Exception:
    # No suggestion beats one on the wrong account.
    return None
  result = booking_templates.build_mapping_result_from_template(
    best["template"],
    transaction,
    entity_type,  # type: ignore[arg-type]
    vat_registered,
    skattekonto_account,
  )
  result["confidence"] = best["confidence"]
  return result


async def _evaluate_counterparty_templates(
  session: AsyncSession, company_id: Any, transaction: Mapping[str, Any], entity_type: str, vat_registered: Any
) -> MappingResult | None:
  """The counterparty template match above its source's bar (auto_learned 0.6, user_approved / sie_import 0.4); any
  failure is non-critical and falls through."""
  try:
    async with session.begin_nested():
      match = await counterparty_templates.find_counterparty_template(session, company_id, transaction)
    if not match:
      return None
    threshold = 0.6 if match.template.get("source") == "auto_learned" else 0.4
    if to_double(match.confidence) < threshold:
      return None
    return counterparty_templates.build_mapping_result_from_counterparty_template(match, transaction, entity_type, vat_registered)  # type: ignore[arg-type]
  except PortStub:
    raise
  except Exception:
    return None


async def _with_learned_dimensions(
  session: AsyncSession, company_id: Any, transaction: Mapping[str, Any], entity_type: str, result: MappingResult, vat_registered: Any
) -> MappingResult:
  """A matched rule carries no dimensions: when the counterparty template the transaction matches (same bar, same
  direction) books the rule's business account, its learned bag rides along. A multi-line pattern lends the bag of its
  business line on that account, only when that bag is unambiguous."""
  if result["default_private"] or result.get("dimensions"):
    return result
  learned = await _evaluate_counterparty_templates(session, company_id, transaction, entity_type, vat_registered)
  if not learned or learned.get("direction_mismatch"):
    return result

  is_expense = to_double(transaction["amount"]) < 0
  business_account = result["debit_account"] if is_expense else result["credit_account"]
  bag: dict[str, str] | None = None
  if learned.get("all_lines_complete"):
    on_account = [line for line in learned["vat_lines"] if line.get("business_line") and line["account_number"] == business_account]
    keys = {dimensions.dimensions_bag_key(dimensions.coerce_dimensions_bag(line.get("dimensions"))) for line in on_account}
    bag = dimensions.coerce_dimensions_bag(on_account[0].get("dimensions") if on_account else None) if len(keys) == 1 else None
  elif (learned["debit_account"] if is_expense else learned["credit_account"]) == business_account:
    bag = dimensions.coerce_dimensions_bag(learned.get("dimensions"))
  return {**result, "dimensions": bag} if bag else result


def _pattern_matches(pattern: str, primary: str, original: str) -> bool:
  """`regex.test(primary) || (original && regex.test(original))` with `new RegExp(pattern, 'i')`; an invalid regex
  falls back to a case-insensitive substring test of both, as the TS's catch does."""
  try:
    regex = js_re(pattern, "i")
  except (re.error, ValueError):
    needle = pattern.lower()
    return needle in primary.lower() or needle in original.lower()
  return regex.search(primary) is not None or (bool(original) and regex.search(original) is not None)


def _matches_rule(rule: Mapping[str, Any], transaction: Mapping[str, Any]) -> bool:
  """matchesRule: MCC codes, the merchant pattern (merchant name or description, or the bank's original text), the
  description pattern (working title or original), and the SEK amount band."""
  mcc_codes = rule.get("mcc_codes")
  if mcc_codes:
    if not transaction.get("mcc_code") or transaction["mcc_code"] not in mcc_codes:
      return False

  if rule.get("merchant_pattern"):
    # A rule on a text that names no one ("INSÄTTNING"), stored before save_user_mapping_rule refused to learn one,
    # matches nothing.
    if not counterparty_templates.mapping_pattern_names_counterparty(rule["merchant_pattern"]):
      return False
    merchant_name = transaction.get("merchant_name") or transaction.get("description") or ""
    original_name = transaction.get("original_description") or ""
    if not _pattern_matches(rule["merchant_pattern"], merchant_name, original_name):
      return False

  if rule.get("description_pattern"):
    original_description = transaction.get("original_description") or ""
    if not _pattern_matches(rule["description_pattern"], transaction.get("description") or "", original_description):
      return False

  # mapping_rules has no currency column: an amount band can only mean SEK. A row with no SEK value skips the rule.
  if rule.get("amount_min") is not None or rule.get("amount_max") is not None:
    sek_amount = _transaction_sek(transaction)
    if sek_amount is None:
      log.warning(
        "mapping rule with a SEK amount band skipped: transaction has no SEK value",
        transactionId=transaction.get("id"),
        currency=transaction.get("currency"),
        ruleId=rule.get("id"),
        ruleName=rule.get("rule_name"),
        amountMin=rule.get("amount_min"),
        amountMax=rule.get("amount_max"),
      )
      return False
    abs_amount = abs(sek_amount)
    if rule.get("amount_min") is not None and abs_amount < to_double(rule["amount_min"]):
      return False
    if rule.get("amount_max") is not None and abs_amount > to_double(rule["amount_max"]):
      return False

  return True


def _build_result(rule: Mapping[str, Any], transaction: Mapping[str, Any], entity_type: str, vat_registered: Any) -> MappingResult:
  """buildResult: the rule's accounts (capitalized above half a prisbasbelopp in SEK, the owner account for a private
  expense) with its VAT lines on the SEK value of the transaction."""
  # The lenient resolver differs from the strict one only on a foreign row with no SEK value, and
  # build_transaction_entry_lines refuses to book exactly that row (TX_MISSING_SEK_VALUE), so its fallback figure never
  # reaches the ledger: it only keeps a suggestion renderable.
  abs_sek_amount = abs(
    to_double(currency.resolve_sek_amount(transaction["amount"], transaction.get("amount_sek"), transaction.get("currency"), transaction.get("exchange_rate")))
  )
  is_expense = to_double(transaction["amount"]) < 0

  debit_account = rule.get("debit_account") or ("6991" if is_expense else "1930")
  credit_account = rule.get("credit_account") or ("1930" if is_expense else "3900")

  capitalization_undecided = False
  if rule.get("capitalized_debit_account"):
    year = int(str(transaction["date"])[:4])
    threshold = rule["capitalization_threshold"] if rule.get("capitalization_threshold") is not None else get_capitalization_threshold(year)
    sek_amount = _transaction_sek(transaction)
    if sek_amount is None:
      capitalization_undecided = True
      log.warning(
        "capitalization threshold undecidable: transaction has no SEK value",
        transactionId=transaction.get("id"),
        currency=transaction.get("currency"),
        ruleId=rule.get("id"),
        ruleName=rule.get("rule_name"),
      )
    elif abs(sek_amount) > to_double(threshold):
      debit_account = rule["capitalized_debit_account"]

  if rule.get("default_private") and is_expense:
    debit_account = owner_settlement_account(entity_type, "withdrawal")  # type: ignore[arg-type]

  vat_treatment = vat_treatment_for_registration(rule.get("vat_treatment"), vat_registered)
  vat_lines: list[VatJournalLine] = []
  if is_expense and not rule.get("default_private") and vat_treatment:
    if vat_treatment == "reverse_charge":
      # Mapping rules carry no supplier country: EU services, the most common reverse-charge purchase. A rule whose
      # account reports the basis itself loses the pair, and takes that account's momssats, in evaluate_mapping_rules
      # (reconcile_rc_basis_with_chart).
      rc_lines = generate_reverse_charge_purchase_lines(base=abs_sek_amount, rate=0.25, kind=DEFAULT_REVERSE_CHARGE_KIND)
      for rcl in rc_lines:
        vat_lines.append(
          {
            "account_number": rcl["account_number"],
            "debit_amount": from_double(to_double(rcl["debit_amount"])),
            "credit_amount": from_double(to_double(rcl["credit_amount"])),
            "description": rcl.get("line_description") or "",
          }
        )
    elif vat_treatment in ("standard_25", "reduced_12", "reduced_6"):
      vat_rate = 0.25 if vat_treatment == "standard_25" else 0.12 if vat_treatment == "reduced_12" else 0.06
      vat_line = generate_input_vat_line(abs_sek_amount, vat_rate)
      if vat_line:
        vat_lines.append(
          {
            "account_number": vat_line["account_number"],
            "debit_amount": from_double(to_double(vat_line["debit_amount"])),
            "credit_amount": from_double(to_double(vat_line["credit_amount"])),
            "description": vat_line.get("line_description") or "",
          }
        )

  confidence = rule["confidence_score"]
  if capitalization_undecided and not to_double(confidence) < 0.3:
    confidence = Decimal("0.3")
  return {
    "rule": rule,  # type: ignore[typeddict-item]
    "debit_account": debit_account,
    "credit_account": credit_account,
    "risk_level": rule["risk_level"],
    "confidence": confidence,
    "requires_review": True if capitalization_undecided else rule["requires_review"],
    "default_private": rule["default_private"],
    "vat_lines": vat_lines,
    "description": (
      f"{rule['rule_name']} (granska: växelkurs saknas, går inte att avgöra om beloppet överstiger halva prisbasbeloppet)"
      if capitalization_undecided
      else rule["rule_name"]
    ),
  }


def _get_default_result(transaction: Mapping[str, Any], bank_account: str = "1930") -> MappingResult:
  """getDefaultResult: uncategorized (6991 / 3900 against the bank), review required."""
  is_expense = to_double(transaction["amount"]) < 0
  return {
    "rule": None,
    "debit_account": "6991" if is_expense else bank_account,
    "credit_account": bank_account if is_expense else "3900",
    "risk_level": "MEDIUM",
    "confidence": Decimal("0.1"),
    "requires_review": True,
    "default_private": False,
    "vat_lines": [],
    "description": "Obokförd transaktion",
  }


def _build_own_account_transfer_result(transaction: Mapping[str, Any], bank_account: str, counter_account: str, is_fx: bool = False) -> MappingResult:
  """buildOwnAccountTransferResult: an outflow debits the counter account, an inflow credits it. Same currency is an
  exact identity match (0.95, auto-bookable); across currencies the FX gain/loss is not captured, so review (0.7)."""
  is_outflow = to_double(transaction["amount"]) < 0
  return {
    "rule": None,
    "debit_account": counter_account if is_outflow else bank_account,
    "credit_account": bank_account if is_outflow else counter_account,
    "risk_level": "MEDIUM" if is_fx else "LOW",
    "confidence": Decimal("0.7") if is_fx else Decimal("0.95"),
    "requires_review": is_fx,
    "default_private": False,
    "vat_lines": [],
    "description": "Överföring mellan egna konton (FX: granska kursvinst/förlust)" if is_fx else "Överföring mellan egna konton",
  }


def apply_settlement_account[T: Mapping[str, Any]](result: T, bank_account: str, transaction_amount: Any, money_ledgers: Sequence[str] = ()) -> T:
  """applySettlementAccount: book a mapping result's bank leg on the transaction's actual settlement account. The bank
  leg is the side build_transaction_entry_lines settles the full amount on (credit for an outflow, debit for an inflow);
  when it names any cash ledger (the 1930 placeholder of the catalog and categories, or the ledger a counterparty
  template or mapping rule was learned on) it moves to the settlement account. The counter leg is never rewritten, so a
  transfer to another own account keeps its other end (settle_bank_leg). `money_ledgers` are the company's card ledgers
  (load_card_ledgers): a bank leg on one moves too."""
  return settle_bank_leg(result, bank_side_of(transaction_amount), bank_account, money_ledgers)


_REGEX_SPECIALS = re.compile(r"[.*+?^${}()|[\]\\]")


async def save_user_mapping_rule(
  session: AsyncSession,
  company_id: Any,
  merchant_name: str,
  debit_account: str,
  credit_account: str,
  is_private: bool,
  user_description: str | None = None,
  template_id: str | None = None,
) -> None:
  """saveUserMappingRule: a company-level merchant rule learned from categorization. With a user description the rule
  is 'user_description' at priority 5 / 0.98 and replaces the merchant's earlier described rule; otherwise 'auto' at
  priority 10 / 0.95 (auto-learned), which a company that does not read auto-learned rows
  (reads_auto_learned_mapping_rules) gets none of. Failures are silent: learned rules are non-critical.

  A merchant text that only says how the money moved ("INSÄTTNING", "KORTKÖP", "ÖVERFÖRING", "BG-BETALNING") names no
  one and teaches nothing: the next row with that text is someone else (crm#1707), so no rule is saved, whichever door
  booked the row."""
  if not counterparty_templates.names_counterparty(merchant_name):
    return
  escaped = _REGEX_SPECIALS.sub(lambda m: "\\" + m.group(0), merchant_name)
  if user_description:
    try:
      async with session.begin_nested():
        await session.execute(
          text("DELETE FROM mapping_rules WHERE company_id = CAST(:c AS uuid) AND merchant_pattern = :p AND source = 'user_description'"),
          {"c": str(company_id), "p": escaped},
        )
    except Exception:
      pass
    await _insert_rule(
      session,
      company_id,
      rule_name=f"Described: {merchant_name}",
      priority=5,
      merchant_pattern=escaped,
      debit_account=debit_account,
      credit_account=credit_account,
      default_private=is_private,
      confidence_score=Decimal("0.98"),
      source="user_description",
      user_description=user_description,
      template_id=template_id or None,
    )
  elif reads_auto_learned_mapping_rules(company_id):
    await _insert_rule(
      session,
      company_id,
      rule_name=f"Learned: {merchant_name}",
      priority=10,
      merchant_pattern=escaped,
      debit_account=debit_account,
      credit_account=credit_account,
      default_private=is_private,
      confidence_score=Decimal("0.95"),
      source=AUTO_LEARNED_MAPPING_SOURCE,
      user_description=None,
      template_id=None,
    )


async def _insert_rule(session: AsyncSession, company_id: Any, **values: Any) -> None:
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO mapping_rules (company_id, rule_name, rule_type, priority, merchant_pattern, debit_account, credit_account,
                                     risk_level, default_private, requires_review, confidence_score, source, user_description, template_id)
          VALUES (CAST(:company_id AS uuid), :rule_name, 'merchant_name', :priority, :merchant_pattern, :debit_account, :credit_account,
                  'NONE', :default_private, false, :confidence_score, :source, :user_description, :template_id)
        """),
        {"company_id": str(company_id), **values},
      )
  except Exception:
    # Silently fail: saving learned rules is non-critical.
    pass
