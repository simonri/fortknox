"""verifikatTemplateShape of lib/bookkeeping/counterparty-templates.ts at f55bc8614: what one posted verifikat teaches as a
counterparty template (port/bookkeeping's text, verbatim, for api.transactions.booking_precedent).

A file of its own because this branch's counterparty_templates.py still learns by the previous pin's extractor, which
bookkeeping's delta replaces whole. Once port/bookkeeping's counterparty_templates.py is in, this file goes and
booking_precedent calls verifikat_template_shape there (stubs/banking.csv).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from api.bookkeeping.counterparty_templates import (
  _REVERSE_CHARGE_VAT_ACCOUNTS,
  UNKNOWN_VAT,
  VAT_ACCOUNT_TREATMENT,
  _has_codes,
  _js_number_text,
  _num,
  _ratio,
  is_settlement_account,
  pattern_replay_plan,
)
from api.bookkeeping.gross_split import rate_of_stated_vat, treatment_for_rate
from api.bookkeeping.vat_entries import (
  DEFAULT_REVERSE_CHARGE_KIND,
  generate_reverse_charge_purchase_lines,
  is_import_basis_account,
  resolve_reverse_charge_rate,
  reverse_charge_kind_for_basis_account,
  reverse_charge_purchases_on,
)
from api.dimensions import service as dimensions
from api.money import js_math_round, round_ore_double


def _is_rounding_account(account: str) -> bool:
  """Rounding account: excluded from pattern extraction."""
  return account == "3740"


def _is_tax_account(account: str) -> bool:
  """Tax/duty accounts in the 24xx range (except 2440 = AP settlement)."""
  return account.startswith("24") and account != "2440"


def _is_vat_account(account: str) -> bool:
  """A known 26xx VAT account."""
  return account.startswith("26") and account in VAT_ACCOUNT_TREATMENT


def _vat_treatment_to_rate(treatment: str) -> float:
  return {"standard_25": 0.25, "reduced_12": 0.12, "reduced_6": 0.06}.get(treatment, 0.0)


@dataclass(slots=True)
class _VoucherLinePattern:
  entries: list[dict[str, Any]]
  settlement_account: str
  settlement_side: Literal["debit", "credit"]
  has_reverse_charge: bool
  # The voucher's fiktiv-moms accounts, sorted and joined; '' for none.
  fiktiv_moms: str
  # The voucher's moms lines as account@rate ('unknown' for a rate that could not be read), sorted and joined.
  vat_key: str


def _extract_voucher_line_pattern(lines: Sequence[Mapping[str, Any]]) -> _VoucherLinePattern | None:
  """A line pattern from one SIE voucher, or None when the voucher can't be represented as one."""
  settlement: list[Mapping[str, Any]] = []
  vat: list[Mapping[str, Any]] = []
  business: list[Mapping[str, Any]] = []
  fiktiv_moms: set[str] = set()

  for line in lines:
    account = line["account"]
    if is_settlement_account(account):
      settlement.append(line)
    elif _is_rounding_account(account):
      continue  # rounding artifacts
    elif account in _REVERSE_CHARGE_VAT_ACCOUNTS:
      # Fiktiv moms nets to zero inside the voucher: it must not shrink the business ratio base; only remember which
      # accounts it was on.
      fiktiv_moms.add(account)
      continue
    elif _is_vat_account(account):
      vat.append(line)
    else:
      business.append(line)

  # Need at least 1 business account and 1 settlement account
  if not business or not settlement:
    return None
  # Too many distinct accounts: likely a complex/manual entry
  if len({b["account"] for b in business}) > 5:
    return None

  settlement_total = 0.0
  for s in settlement:
    settlement_total += abs(_num(s["amount"]))
  if settlement_total == 0:
    return None

  vat_total = 0.0
  for v in vat:
    vat_total += abs(_num(v["amount"]))
  non_vat_total = settlement_total - vat_total
  if non_vat_total <= 0:
    return None

  # Settlement side from the first settlement line
  settlement_side: Literal["debit", "credit"] = "debit" if _num(settlement[0]["amount"]) >= 0 else "credit"

  entries: list[dict[str, Any]] = []

  # VAT lines: store vat_rate, not ratio. A line whose rate cannot be read keeps no vat_rate: unknown moms
  # (learned_moms), never dropped and never a rate by default. 2641 (debiterad ingående moms) is rate-agnostic in BAS:
  # its lines are one moms, summed, and the rate is read off the voucher's own amounts (rate_of_stated_vat), the rate a
  # replay books on the whole payment. Beside another moms account the base of each is unknowable. Every other moms
  # account names its rate.
  rate_agnostic = "2641"
  input_vat = [v for v in vat if v["account"] == rate_agnostic]
  input_vat_net = round_ore_double(sum((_num(v["amount"]) for v in input_vat), 0.0))
  input_vat_rate = rate_of_stated_vat(abs(input_vat_net), non_vat_total) if len(input_vat) == len(vat) else None
  moms_lines: list[Mapping[str, Any]] = [
    *([{"account": rate_agnostic, "amount": input_vat_net}] if input_vat and input_vat_net != 0 else []),
    *(v for v in vat if v["account"] != rate_agnostic),
  ]
  for v in moms_lines:
    amount = _num(v["amount"])
    rate: float | None
    if v["account"] == rate_agnostic:
      rate = input_vat_rate
    else:
      rate = _vat_treatment_to_rate(VAT_ACCOUNT_TREATMENT[v["account"]])
      if rate == 0:
        continue
    vat_entry: dict[str, Any] = {"account": v["account"], "type": "vat", "side": "debit" if amount >= 0 else "credit"}
    if rate is not None:
      vat_entry["vat_rate"] = rate
    entries.append(vat_entry)

  # Business/tax lines: ratio against non_vat_total
  for b in business:
    amount = _num(b["amount"])
    ratio = abs(amount) / non_vat_total
    entry: dict[str, Any] = {
      "account": b["account"],
      "type": "tax" if _is_tax_account(b["account"]) else "business",
      "side": "debit" if amount >= 0 else "credit",
      "ratio": js_math_round(ratio * 10000) / 10000,
    }
    # Dimensions PR7: carry the source line's bag so SIE-learned templates keep tagging like the history did.
    if _has_codes(b.get("dimensions")):
      entry["dimensions"] = b["dimensions"]
    entries.append(entry)

  vat_key = "+".join(
    _js_sorted(f"{e['account']}@{_js_number_text(e['vat_rate']) if e.get('vat_rate') is not None else UNKNOWN_VAT}" for e in entries if e["type"] == "vat")
  )
  return _VoucherLinePattern(entries, settlement[0]["account"], settlement_side, len(fiktiv_moms) > 0, ",".join(_js_sorted(fiktiv_moms)), vat_key)


def _js_sorted(values: Any) -> list[str]:
  """`[...values].sort()`: by UTF-16 code units."""
  return sorted(values, key=lambda a: a.encode("utf-16-be", "surrogatepass"))


# The amount a replay is simulated on (_replayed_fiktiv_moms_key): large enough that no ratio rounds away.
REPLAY_PROBE_AMOUNT = 10000


def _replayed_fiktiv_moms_key(entries: Sequence[Mapping[str, Any]], settlement_side: Literal["debit", "credit"]) -> str | None:
  """The fiktiv-moms accounts a learned shape books when it is replayed, sorted and joined, '' when it books none. A
  simple shape replays the legacy set, and only on a purchase without a deductible moms line beside it; a line
  pattern replays its basis pair's set, none without a pair. Both settled on their cost lines as the booking door
  settles them (reverse_charge_purchases_on) with no momskod known. None when the replay would book the purchase's
  basis twice: a cost line on an import account (4545-4547, ruta 50) beside a reverse-charge basis pair."""
  if _is_simple_shape(entries):
    business = next((e for e in entries if e.get("type") == "business"), None)
    # A business line on the credit side is a sale or a credit note, and so is a template whose settlement is
    # debited: the simple builder books reverse charge on neither sign of them.
    if business is None or business.get("side") != "debit" or settlement_side != "credit" or any(e.get("type") == "vat" for e in entries):
      return ""
    purchase: dict[str, Any] = {"base": REPLAY_PROBE_AMOUNT, "rate": resolve_reverse_charge_rate({}), "kind": DEFAULT_REVERSE_CHARGE_KIND}
    cost_lines = [{"account": business["account"], "amount": REPLAY_PROBE_AMOUNT}]
  else:
    # As _build_multi_line_mapping_result shares a payment with no moms line.
    plan = pattern_replay_plan(entries)
    if not plan.rc_pair:
      return ""
    cost_lines = [
      {"account": e["account"], "amount": round_ore_double(REPLAY_PROBE_AMOUNT * (_ratio(e) or 0) * plan.ratio_scale)}
      for e in plan.entries
      if e.get("type") == "business" and e.get("side") == plan.rc_pair.basis.get("side") and (_ratio(e) or 0) > 0
    ]
    purchase = {"base": REPLAY_PROBE_AMOUNT, "rate": plan.rc_pair.rate, "kind": plan.rc_pair.kind}
  if any(is_import_basis_account(line["account"]) for line in cost_lines):
    return None
  accounts: dict[str, None] = {}
  for p in reverse_charge_purchases_on(purchase, cost_lines, {}):
    for line in generate_reverse_charge_purchase_lines(base=p["base"], kind=p["kind"], rate=p.get("rate"), basis_base=p.get("basis_base")):
      if line["account_number"] in _REVERSE_CHARGE_VAT_ACCOUNTS:
        accounts[line["account_number"]] = None
  return ",".join(_js_sorted(accounts))


def _repeats_account(entries: Sequence[Mapping[str, Any]]) -> bool:
  """Whether an account occurs on more than one of the entries."""
  return len({e["account"] for e in entries}) != len(entries)


def _is_simple_shape(entries: Sequence[Mapping[str, Any]]) -> bool:
  """A shape the simple builder books from the legacy fields: one business line, at most one VAT line, no tax line.
  Any other is stored as a line_pattern."""
  business = 0
  vat = 0
  for e in entries:
    if e.get("type") == "tax":
      return False
    if e.get("type") == "business":
      business += 1
    if e.get("type") == "vat":
      vat += 1
  return business == 1 and vat <= 1


def _normalize_ratios(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Normalize the non-VAT ratios of a line pattern to sum to exactly 1.0 (the remainder on the largest entry)."""
  ratio_entries = [e for e in entries if "ratio" in e]
  if not ratio_entries:
    return entries

  ratio_sum = 0.0
  for e in ratio_entries:
    ratio_sum += _num(e.get("ratio"))
  if ratio_sum == 0:
    return entries

  result = [dict(e) if "ratio" not in e else {**e, "ratio": js_math_round((_num(e["ratio"]) / ratio_sum) * 10000) / 10000} for e in entries]

  normalized_ratio_entries = [e for e in result if "ratio" in e]
  new_sum = 0.0
  for e in normalized_ratio_entries:
    new_sum += _num(e.get("ratio"))
  diff = js_math_round((1.0 - new_sum) * 10000) / 10000
  if diff != 0 and normalized_ratio_entries:
    largest = normalized_ratio_entries[0]
    for b in normalized_ratio_entries[1:]:
      largest = largest if _num(largest.get("ratio")) >= _num(b.get("ratio")) else b
    largest["ratio"] = js_math_round((_num(largest.get("ratio")) + diff) * 10000) / 10000
  return result


def _average_line_patterns(voucher_patterns: list[_VoucherLinePattern]) -> list[dict[str, Any]]:
  """Average the line patterns of several vouchers into one normalized pattern. A dimensions bag survives only when
  EVERY occurrence of the account carries the identical bag."""
  if not voucher_patterns:
    return []
  if len(voucher_patterns) == 1:
    return _normalize_ratios(voucher_patterns[0].entries)

  account_map: dict[str, dict[str, Any]] = {}
  for vp in voucher_patterns:
    for entry in _normalize_ratios(vp.entries):
      existing = account_map.get(entry["account"])
      if existing is None:
        account_map[entry["account"]] = {
          "type": entry["type"],
          "side": entry["side"],
          "ratios": [entry["ratio"]] if "ratio" in entry else [],
          "vat_rate": entry.get("vat_rate"),
          "dimensions": entry.get("dimensions"),
          "dimensions_consistent": True,
        }
      else:
        if "ratio" in entry:
          existing["ratios"].append(entry["ratio"])
        bag_key = dimensions.dimensions_bag_key
        if existing["dimensions_consistent"] and bag_key(existing["dimensions"]) != bag_key(entry.get("dimensions")):
          existing["dimensions_consistent"] = False
          existing["dimensions"] = None

  entries: list[dict[str, Any]] = []
  for account, data in account_map.items():
    entry = {"account": account, "type": data["type"], "side": data["side"]}
    if data["vat_rate"] is not None:
      entry["vat_rate"] = data["vat_rate"]
    if data["ratios"]:
      total = 0.0
      for r in data["ratios"]:
        total += _num(r)
      entry["ratio"] = js_math_round((total / len(data["ratios"])) * 10000) / 10000
    if data["dimensions_consistent"] and _has_codes(data["dimensions"]):
      entry["dimensions"] = data["dimensions"]
    entries.append(entry)

  return _normalize_ratios(entries)


def _template_fields_from_voucher_patterns(voucher_patterns: list[_VoucherLinePattern]) -> dict[str, Any] | None:
  """templateFieldsFromVoucherPatterns: the template fields a group of same-shaped verifikat teaches (debit_account,
  credit_account, vat_treatment, vat_account, line_pattern): the averaged line pattern, and the legacy fields the
  simple builder reads. A simple shape is stored on the legacy fields alone; any other keeps its line_pattern. The
  settlement leg is the first verifikat's. None when the replay of what it teaches would book its fiktiv moms on other
  accounts (#997), would book a basis twice, or (a line pattern with a basis pair) books a basis or offset account
  twice in one voucher. One rule for the SIE learner and the bank-link learner (link-learning.ts)."""
  avg_pattern = _average_line_patterns(voucher_patterns)

  settlement_account = voucher_patterns[0].settlement_account
  settlement_side = voucher_patterns[0].settlement_side
  rc_pair = None if _is_simple_shape(avg_pattern) else pattern_replay_plan(avg_pattern).rc_pair
  if rc_pair is not None or any(vp.fiktiv_moms != "" for vp in voucher_patterns):
    replayed = _replayed_fiktiv_moms_key(avg_pattern, settlement_side)

    def is_pair_leg(account: str) -> bool:
      return (
        reverse_charge_kind_for_basis_account(account) is not None
        or (rc_pair is not None and account == rc_pair.basis["account"])
        or (rc_pair is not None and account == rc_pair.offset["account"])
      )

    if replayed is None or any(
      vp.fiktiv_moms != replayed or (rc_pair is not None and _repeats_account([e for e in vp.entries if is_pair_leg(e["account"])])) for vp in voucher_patterns
    ):
      return None

  business_entries = [e for e in avg_pattern if e["type"] == "business"]
  vat_entries = [e for e in avg_pattern if e["type"] == "vat"]
  is_simple = _is_simple_shape(avg_pattern)

  # Primary business account (largest ratio; a stable descending sort)
  business_entries.sort(key=lambda e: -_num(e.get("ratio")))
  primary_business = business_entries[0] if business_entries else None

  if settlement_side == "debit":
    debit_account = settlement_account
    credit_account = primary_business["account"] if primary_business is not None else settlement_account
  else:
    debit_account = primary_business["account"] if primary_business is not None else settlement_account
    credit_account = settlement_account

  # VAT info from the first VAT entry. The learned rate is authoritative (for 2641 it was inferred from the voucher
  # amounts). A moms line whose rate could not be read makes the template's moms unknown.
  first_vat = vat_entries[0] if vat_entries else None
  vat_account = first_vat["account"] if first_vat is not None else None
  vat_treatment: str | None
  if any(e.get("vat_rate") is None for e in vat_entries):
    vat_treatment = UNKNOWN_VAT
  elif first_vat is not None and first_vat.get("vat_rate") is not None:
    vat_treatment = treatment_for_rate(_num(first_vat["vat_rate"]))
  else:
    vat_treatment = None

  # Reverse-charge counterparty (fiktiv moms in every source voucher, no deductible VAT): the simple builder
  # regenerates the RC legs from the treatment, so record it on the legacy fields.
  if is_simple and not vat_account and all(vp.has_reverse_charge for vp in voucher_patterns):
    vat_treatment = "reverse_charge"
    vat_account = "2645"

  return {
    "debit_account": debit_account,
    "credit_account": credit_account,
    "vat_treatment": vat_treatment,
    "vat_account": vat_account,
    "line_pattern": None if is_simple else avg_pattern,
  }


def _pattern_account_set(entries: Sequence[Mapping[str, Any]]) -> str:
  """The SIE learner's group key: the pattern's accounts, sorted and joined."""
  return "+".join(_js_sorted(e["account"] for e in entries))


def verifikat_template_shape(lines: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
  """verifikatTemplateShape: what one posted verifikat teaches as a counterparty template, read the way the SIE
  learner reads an imported voucher: its template fields (_template_fields_from_voucher_patterns) plus `account_set`,
  the shape's account key. `lines` ({account, amount, dimensions?}) are signed like SIE amounts (debit positive).
  None when the verifikat cannot be a pattern or when its replay would book its fiktiv moms on other accounts."""
  pattern = _extract_voucher_line_pattern(lines)
  if pattern is None:
    return None
  fields = _template_fields_from_voucher_patterns([pattern])
  if fields is None:
    return None
  return {"account_set": _pattern_account_set(pattern.entries), **fields}
