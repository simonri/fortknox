"""A konteringsrad's momskod (port of src/lib/bookkeeping/voucher-line-vat-code.ts, crm#1096).

The momsdeklaration reads account numbers, never a per-line tag, so a momskod on a line cannot be stored and honoured
later: it becomes the lines that put the purchase in its rutor. Every booking surface does that for a reverse-charge
purchase through generate_reverse_charge_purchase_lines (the fiktiv-moms pair 2645|2647 D / 26x4 K, rutor 30-32 and 48,
and the basis pair 44xx|45xx D / 4598 K, rutor 20-24). This module wires that one producer to a voucher line; no VAT
formula lives here.

The line's account decides what a momskod may be (vat_code_rule_for_account), read from the chart row exactly as the
declaration reads it. Only reverse-charge purchases are offered: their generated lines net to zero inside the
verifikat, so a momskod never changes an amount the user typed or the balance.

Here are the rule and what the v1 voucher API and the MCP tool create_voucher post for a line's vat_code
(expand_voucher_line_vat_codes). What only the manual verifikat form does lives in its web copy
(apps/web/src/lib/bookkeeping/voucher-line-vat-code.ts): an account's own code switching itself on
(groupVoucherLinesWithVatCodes without a choice), vatCodeAfterAccountChange and foldGeneratedVatLines.
"""

import math
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict, get_args

from api.bookkeeping.line_side import js_number_or_zero
from api.common.js_json import js_number, js_to_number
from api.common.js_regex import js_re
from api.common.refusal import FieldIssue
from api.money import from_double, js_math_round, round_ore_double, to_double

type VoucherLineVatKind = Literal["eu_goods", "eu_services", "non_eu_services", "domestic_services"]
VOUCHER_LINE_VAT_KINDS: tuple[VoucherLineVatKind, ...] = get_args(VoucherLineVatKind.__value__)
VOUCHER_LINE_VAT_RATES: tuple[float, ...] = (0.25, 0.12, 0.06)

type ChartVatRow = Mapping[str, Any]
"""The chart_of_accounts columns the rule reads: {default_vat_treatment, default_vat_rate}."""


class VoucherLineVatCode(TypedDict):
  kind: VoucherLineVatKind
  rate: float


class VoucherLineVatCodeRule(TypedDict):
  """What a momskod may be on a line, decided by its account:

  - none: no momskod. Not a purchase cost account (BAS class 4-6), the 4598 offset itself, an account that reports
    another purchase box (trepartshandel ruta 37, the import basis ruta 50), or one whose own reverse-charge momskod
    carries no self-assessment rate.
  - fixed: the account reports its own ruta 20-24: a BAS basis account (4531 is tjänster utanför EU at 25 %) or a class
    4-6 account whose kontoplan momskod is a reverse-charge purchase. Box and rate are the account's (`code`, `box`): the
    momskod only adds the fiktiv moms beside it.
  - free: an ordinary cost account. Any kind and rate; the basis pair books the box."""

  mode: Literal["none", "free", "fixed"]
  code: NotRequired[VoucherLineVatCode]
  box: NotRequired[str]


class ReverseChargeAccountConflict(TypedDict):
  """Why a cost account cannot take a reverse-charge purchase: it is the basis pair's own offset 4598 (basis_offset), it
  declares the purchase in a box outside 20-24 (other_box, `box`), its reverse-charge momskod has no momssats of 25, 12
  or 6 % (no_rate), or it reports its own ruta 20-24 (`box`, for `kind`) and the stated kind names another
  (other_kind)."""

  reason: Literal["basis_offset", "other_box", "no_rate", "other_kind"]
  box: NotRequired[str]
  kind: NotRequired[VoucherLineVatKind]


# A purchase cost account: BAS class 4-6, the 4598 offset included.
_COST_ACCOUNT = re.compile(r"[4-6][0-9]{3}")


def _configured_treatment(row: ChartVatRow | None) -> str | None:
  """The row's momskod when it is one, as isAccountVatTreatment reads it (null is none)."""
  from api.vat import service as vat

  treatment = row.get("default_vat_treatment") if row else None
  return treatment if treatment is not None and vat.is_account_vat_treatment(treatment) else None


def _purchase_box(account_number: str, row: ChartVatRow | None) -> str | None:
  """The box a debit on the account reports, as the declaration resolves it: a configured momskod decides
  (resolve_vat_treatment_ruta), otherwise the fixed BAS map."""
  from api.vat import moms_box_mapping
  from api.vat import service as vat

  treatment = _configured_treatment(row)
  if treatment is not None:
    mapping = vat.resolve_vat_treatment_ruta(treatment, int(account_number[0]), account_number)  # type: ignore[arg-type]
    return mapping["box"] if mapping else None
  box = moms_box_mapping.get_box_for_account(account_number)
  return f"ruta{box}" if box else None


def _voucher_rate(rate: Any) -> float | None:
  number = math.nan if rate is None else (js_to_number(rate) if isinstance(rate, str) else to_double(rate))
  return number if number in VOUCHER_LINE_VAT_RATES else None


def _own_vat_code(account_number: str, row: ChartVatRow | None) -> VoucherLineVatCode | None:
  """The momskod an account with its own ruta 20-24 stands for: a configured reverse-charge purchase code at the rate the
  declaration buckets the account's basis at (the configured momssats, else the treatment's default), or an unconfigured
  BAS basis account read by its number."""
  from api.bookkeeping import vat_entries
  from api.reports.vat_filing_gate import rc_basis_account_rate
  from api.vat import service as vat

  treatment = _configured_treatment(row)
  if treatment is not None:
    # On a domestic account the kind only picks the 2647 input leg: the account reports its own ruta 23/24.
    kind = "domestic_services" if treatment == "reverse_charge_domestic" else vat_entries.REVERSE_CHARGE_TREATMENT_KINDS.get(treatment)
    if kind is None:
      return None
    configured = row.get("default_vat_rate") if row else None
    rate = _voucher_rate(configured if configured is not None else vat.default_rate_for_vat_treatment(treatment, int(account_number[0])))  # type: ignore[arg-type]
    return None if rate is None else {"kind": kind, "rate": rate}
  basis = vat_entries.reverse_charge_kind_for_basis_account(account_number)
  if basis is not None and (basis_rate := _voucher_rate(basis["rate"])) is not None:
    return {"kind": basis["kind"], "rate": basis_rate}
  # The basis accounts left are domestic goods (4415-4417, ruta 23): no producer kind of their own, and 2647 is still
  # their input leg.
  goods_rate = rc_basis_account_rate(account_number)
  return {"kind": "domestic_services", "rate": goods_rate} if goods_rate else None


def vat_code_rule_for_account(account_number: str, row: ChartVatRow | None) -> VoucherLineVatCodeRule:
  """vatCodeRuleForAccount: see VoucherLineVatCodeRule. `row` is the account's chart row, None when the chart holds
  none."""
  from api.bookkeeping.vat_entries import RC_BASIS_BOXES, RC_BASIS_OFFSET_ACCOUNT

  if _COST_ACCOUNT.fullmatch(account_number) is None or account_number == RC_BASIS_OFFSET_ACCOUNT:
    return {"mode": "none"}
  box = _purchase_box(account_number, row)
  if box is None:
    return {"mode": "free"}
  if box not in RC_BASIS_BOXES:
    return {"mode": "none"}
  code = _own_vat_code(account_number, row)
  return {"mode": "fixed", "code": code, "box": box} if code else {"mode": "none"}


def reverse_charge_account_conflict(
  account: str, row: ChartVatRow | None, stated_kind: VoucherLineVatKind | None = None
) -> ReverseChargeAccountConflict | None:
  """reverseChargeAccountConflict: why a reverse-charge purchase cannot be booked on `account`, or None when it can: an
  ordinary cost account, or one outside class 4-6, takes it with the basis pair, one with its own box without it.

  Only a `stated_kind` is compared, and by box, not by kind: an account for domestic goods (4415-4417) reports ruta 23
  under domestic_services, which names ruta 24, and no kind names ruta 23. Without one the account's own box is the
  purchase's."""
  from api.bookkeeping.vat_entries import RC_BASIS_BOXES, RC_BASIS_OFFSET_ACCOUNT, reverse_charge_kind_ruta

  rule = vat_code_rule_for_account(account, row)
  if rule["mode"] == "fixed":
    if stated_kind and reverse_charge_kind_ruta(stated_kind) != rule["box"]:
      return {"reason": "other_kind", "box": rule["box"], "kind": rule["code"]["kind"]}
    return None
  if rule["mode"] == "free" or _COST_ACCOUNT.fullmatch(account) is None:
    return None
  if account == RC_BASIS_OFFSET_ACCOUNT:
    return {"reason": "basis_offset"}
  # The rule's two other ways to none: a box outside 20-24, or one inside them with no own code (its momskod has no
  # Swedish rate).
  box = _purchase_box(account, row)
  return {"reason": "other_box", "box": box} if box and box not in RC_BASIS_BOXES else {"reason": "no_rate"}


def vat_code_basis_box(rule: VoucherLineVatCodeRule, code: VoucherLineVatCode) -> str:
  """vatCodeBasisBox: the box the purchase's base lands in, the account's own on a fixed account, the kind's basis box
  otherwise."""
  from api.bookkeeping.vat_entries import reverse_charge_kind_ruta

  return rule["box"] if rule["mode"] == "fixed" else reverse_charge_kind_ruta(code["kind"])


def _amount(value: Any) -> float:
  return round_ore_double(js_number_or_zero(value))


def vat_code_lines_for_line(line: Mapping[str, Any], rule: VoucherLineVatCodeRule, code: VoucherLineVatCode) -> list[dict[str, Any]]:
  """vatCodeLinesForLine: the lines `code` generates on a line, in the engine's shape: the producer run on the line's
  amount, which is the beskattningsunderlag (the seller charged no VAT, and the amounts are SEK). No basis pair on a
  fixed account: it reports the base itself. A credit-side line, a credit note, mirrors every generated line, reversing
  the self-assessment as a supplier credit note does. Empty without a positive amount or on a 'none' account."""
  from api.bookkeeping.vat_entries import generate_reverse_charge_purchase_lines

  if rule["mode"] == "none":
    return []
  debit, credit = _amount(line.get("debit_amount")), _amount(line.get("credit_amount"))
  base = debit if debit > 0 else credit
  if not (base > 0):
    return []
  generated = generate_reverse_charge_purchase_lines(base=base, rate=code["rate"], kind=code["kind"], basis_base=0 if rule["mode"] == "fixed" else base)
  if debit > 0:
    return generated
  return [{**line, "debit_amount": line["credit_amount"], "credit_amount": line["debit_amount"]} for line in generated]


class ExpandedLines(TypedDict):
  ok: Literal[True]
  lines: list[dict[str, Any]]


class RefusedVatCodes(TypedDict):
  ok: Literal[False]
  refusals: list[FieldIssue]


type ExpandedVoucherLines = ExpandedLines | RefusedVatCodes
"""The verifikat expand_voucher_line_vat_codes posts, or why a line's momskod cannot post as asked."""

type AccountNamesLoader = Callable[[Sequence[str]], Awaitable[Mapping[str, str]]]
"""Account names by number for the accounts asked, as the kontoplan holds them (absent: not in the chart)."""


@dataclass(slots=True)
class _CodedLine:
  """One line of the request: its account's rule, the lines its vat_code generates, and the accounts among them another
  line also books by hand (the purchase would be declared twice)."""

  account: str
  rule: VoucherLineVatCodeRule
  requested: Mapping[str, Any] | None
  generated: list[dict[str, Any]] = field(default_factory=list)
  conflicts: list[str] = field(default_factory=list)


def _offered_code(requested: Mapping[str, Any]) -> VoucherLineVatCode | None:
  """The requested code when its kind and rate are ones the producer has."""
  from api.bookkeeping.vat_entries import is_reverse_charge_kind

  kind, rate = requested.get("kind"), requested.get("rate")
  if not is_reverse_charge_kind(kind) or isinstance(rate, str | bool) or (number := _voucher_rate(rate)) is None:
    return None
  return {"kind": kind, "rate": number}  # type: ignore[typeddict-item]


def _group_coded_lines(lines: Sequence[Mapping[str, Any]], chart: Mapping[str, ChartVatRow]) -> list[_CodedLine]:
  """groupVoucherLinesWithVatCodes for lines whose choice is always made (a code, or none)."""
  typed = Counter(line["account_number"] for line in lines if line["account_number"])
  groups = []
  for line in lines:
    account = line["account_number"]
    requested = line.get("vat_code")
    group = _CodedLine(account, vat_code_rule_for_account(account, chart.get(account)), requested)
    groups.append(group)
    if requested is None or group.rule["mode"] == "none":
      continue
    code = group.rule["code"] if group.rule["mode"] == "fixed" else _offered_code(requested)
    if code is None:
      continue
    group.generated = vat_code_lines_for_line(line, group.rule, code)
    generated = dict.fromkeys(g["account_number"] for g in group.generated)
    group.conflicts = [a for a in generated if typed[a] - (a == account) > 0]
  return groups


def _vat_code_text(code: VoucherLineVatCode) -> str:
  return f'{{"kind":"{code["kind"]}","rate":{js_number(code["rate"])}}}'


def _percent(rate: float) -> str:
  return js_number(js_math_round(rate * 100))


def _vat_code_refusal(group: _CodedLine, requested: Mapping[str, Any]) -> tuple[str, str] | None:
  """vatCodeRefusal: why a requested momskod cannot post as asked, (en, sv), or None when it can."""
  from api.bookkeeping.vat_entries import RC_BASIS_OFFSET_ACCOUNT

  code = _offered_code(requested)
  if code is None:
    shape = f'{{"kind": {" | ".join(VOUCHER_LINE_VAT_KINDS)}, "rate": {" | ".join(map(js_number, VOUCHER_LINE_VAT_RATES))}}}'
    return f"vat_code must be {shape}.", f"Momskoden måste vara {shape}."
  account, rule = group.account, group.rule
  if rule["mode"] == "none":
    if _COST_ACCOUNT.fullmatch(account) is not None and account != RC_BASIS_OFFSET_ACCOUNT:
      return (
        f"Account {account} takes no vat_code: it reports a momsruta outside 20-24 (trepartshandel, import), or its reverse-charge momskod in "
        + "the kontoplan has no momssats of 25, 12 or 6 %.",
        f"Konto {account} kan inte ha en momskod: det redovisar en momsruta utanför 20-24 (trepartshandel, import), eller så har dess momskod "
        + "för omvänd moms ingen momssats på 25, 12 eller 6 % i kontoplanen.",
      )
    return (
      f"Account {account} takes no vat_code: reverse charge (omvänd moms) goes on the purchase's cost account (BAS class 4-6, never 4598).",
      f"Konto {account} kan inte ha en momskod: omvänd moms anges på inköpets kostnadskonto (BAS-klass 4-6, aldrig 4598).",
    )
  if rule["mode"] == "fixed" and code != rule["code"]:
    box, rate, own = rule["box"].replace("ruta", ""), _percent(rule["code"]["rate"]), _vat_code_text(rule["code"])
    return (
      f"Account {account} reports ruta {box} at {rate} % itself, so its only vat_code is {own}. Send that, or book the purchase on an ordinary "
      + "cost account to choose another.",
      f"Konto {account} redovisar själv ruta {box} med {rate} %, så dess enda momskod är {own}. Ange den, eller bokför inköpet på ett vanligt "
      + "kostnadskonto för att välja en annan.",
    )
  if not group.generated:
    return (
      "A vat_code needs a debit or credit amount on its line: that amount is the beskattningsunderlag.",
      "En momskod kräver ett belopp i debet eller kredit på raden: beloppet är beskattningsunderlaget.",
    )
  if group.conflicts:
    accounts = ", ".join(sorted(group.conflicts))
    return (
      f"The vat_code creates {accounts} itself and the voucher also books {accounts} on lines of its own: the purchase would be counted twice. "
      + "Remove the vat_code or those lines; if they are another purchase, book it in a voucher of its own.",
      f"Momskoden skapar {accounts} själv och verifikatet bokför också {accounts} på egna rader: köpet skulle räknas två gånger. Ta bort "
      + "momskoden eller de raderna; är de ett annat inköp bokförs det i ett eget verifikat.",
    )
  return None


def _basis_account_refusal(group: _CodedLine, requested: Mapping[str, Any], chart: Mapping[str, ChartVatRow]) -> tuple[str, str] | None:
  """basisAccountRefusal: why the basis pair of a requested code would not declare what was asked, (en, sv), or None when
  it does. The declaration reads the BAS basis account of the kind and rate by its kontoplan momskod and momssats when it
  has them, so where a company has set it to another box or sats the basis would land there, away from the fiktiv moms
  the same code books."""
  from api.bookkeeping.vat_entries import is_reverse_charge_basis_account

  account = next((g["account_number"] for g in group.generated if is_reverse_charge_basis_account(g["account_number"])), None)
  code = _offered_code(requested)
  if account is None or code is None:
    return None
  reports = vat_code_rule_for_account(account, chart.get(account))
  box = vat_code_basis_box(group.rule, code)
  if reports["mode"] == "fixed" and reports["box"] == box and reports["code"]["rate"] == code["rate"]:
    return None

  def ruta_at_rate(ruta: str, rate: float) -> tuple[str, str]:
    name, percent = f"ruta {ruta.replace('ruta', '')}", _percent(rate)
    return f"{name} at {percent} %", f"{name} med {percent} %"

  asked_en, asked_sv = ruta_at_rate(box, code["rate"])
  actual_en, actual_sv = (
    ruta_at_rate(reports["box"], reports["code"]["rate"])
    if reports["mode"] == "fixed"
    else ("no ruta 20-24 at 25, 12 or 6 %", "ingen ruta 20-24 med 25, 12 eller 6 %")
  )
  return (
    f"The vat_code books its basis on {account}, which the kontoplan sets to report {actual_en}, not {asked_en}: the purchase would be declared "
    + f"in another ruta or momssats than asked. Correct the momskod and momssats of {account} in the kontoplan, or book the purchase on an "
    + f"account that reports {asked_en} itself.",
    f"Momskoden bokför underlaget på {account}, som enligt kontoplanen redovisar {actual_sv}, inte {asked_sv}: inköpet skulle deklareras i en "
    + f"annan ruta eller momssats än den begärda. Rätta momskod och momssats på {account} i kontoplanen, eller bokför inköpet på ett konto som "
    + f"självt redovisar {asked_sv}.",
  )


# Words a reverse-charge basis account's name carries in every chart Accounted has seen (BAS, Fortnox, Visma, English
# and truncated imports): the region or the reverse charge itself. A name without any of them ("Förråd - studio och
# location") is the company's own account that reuses the BAS number for something else (crm#1453).
_BASIS_NAME_VOCABULARY = js_re(
  r"\b(?:eu|eg)\b|eu-|utanf|utom|import|impo\b|omv|reverse|countr|sverige|\bsv\b|byggmoms|ueu|fr(?:å|a)n (?:ett|annat)|\bfr annat|förvärv|forvarv", "i"
)


def names_reverse_charge_basis(account_name: str) -> bool:
  """namesReverseChargeBasis: whether a kontoplan name reads as a reverse-charge basis account."""
  return _BASIS_NAME_VOCABULARY.search(account_name) is not None


async def _renamed_basis_accounts(
  groups: Sequence[_CodedLine], chart: Mapping[str, ChartVatRow], load_names: AccountNamesLoader
) -> tuple[dict[str, str], list[FieldIssue]]:
  """renamedBasisAccounts: where the basis pair goes when the BAS basis account is one the company renamed to something
  else (crm#1453): the company's own basis account for the same box and rate (a class 4-6 account whose momskod reports
  it and whose name reads as a basis account), or a refusal when it has none."""
  from api.bookkeeping.vat_entries import RC_BASIS_OFFSET_ACCOUNT, is_reverse_charge_basis_account

  generated = dict.fromkeys(line["account_number"] for group in groups for line in group.generated)
  basis_accounts = [account for account in generated if is_reverse_charge_basis_account(account) and account not in chart]
  if not basis_accounts:
    return {}, []

  own_rules = {
    account: rule
    for account, row in chart.items()
    if _COST_ACCOUNT.fullmatch(account) is not None
    and account != RC_BASIS_OFFSET_ACCOUNT
    and not is_reverse_charge_basis_account(account)
    and (rule := vat_code_rule_for_account(account, row))["mode"] == "fixed"
  }
  names = await load_names([*basis_accounts, *own_rules])
  substitutes: dict[str, str] = {}
  renamed: set[str] = set()
  for account in basis_accounts:
    name = names.get(account)
    # Not in the chart: the booking activates it from BAS, with its BAS meaning.
    if name is None or names_reverse_charge_basis(name):
      continue
    reports = vat_code_rule_for_account(account, None)
    own = next(
      (
        candidate
        for candidate, rule in own_rules.items()
        if reports["mode"] == "fixed"
        and rule["box"] == reports["box"]
        and rule["code"]["rate"] == reports["code"]["rate"]
        and names_reverse_charge_basis(names.get(candidate) or "")
      ),
      None,
    )
    if own is not None:
      substitutes[account] = own
    else:
      renamed.add(account)

  refusals = []
  for index, group in enumerate(groups):
    account = next((line["account_number"] for line in group.generated if line["account_number"] in renamed), None)
    if account is None:
      continue
    box = vat_code_rule_for_account(account, None).get("box", "20-24").replace("ruta", "")
    name = names.get(account) or ""
    refusals.append(
      FieldIssue(
        field=f"lines.{index}.vat_code",
        en=f'The vat_code books its basis (ruta {box}) on {account}, but the kontoplan names {account} "{name}", not a reverse-charge basis '
        + f"account, and no other account reports ruta {box}: the basis would land on an account used for something else. If {account} is not "
        + "used for anything else, rename it to its BAS meaning; otherwise give an account of your own the reverse-charge momskod for ruta "
        + f"{box} in the kontoplan and book the purchase on it.",
        sv=f'Momskoden bokför underlaget (ruta {box}) på {account}, men i kontoplanen heter {account} "{name}" och är inget konto för underlag '
        + f"vid omvänd moms, och inget annat konto redovisar ruta {box}: underlaget skulle hamna på ett konto som används till annat. Används "
        + f"{account} inte till något annat, byt tillbaka namnet till BAS-betydelsen; annars ge ett eget konto momskoden för omvänd moms i ruta "
        + f"{box} i kontoplanen och bokför inköpet på det.",
      )
    )
  return substitutes, refusals


async def expand_voucher_line_vat_codes(
  lines: Sequence[Mapping[str, Any]], load_chart: Callable[[], Awaitable[Mapping[str, ChartVatRow]]], load_names: AccountNamesLoader | None = None
) -> ExpandedVoucherLines:
  """expandVoucherLineVatCodes: the verifikat a voucher request posts (crm#1096), each line followed by the lines its
  vat_code generates.

  Explicit only: a line without a vat_code generates nothing, also on an account with its own box (4531), where the form
  switches the account's code on by itself. An integration posts the lines it sends unless it asks for more.

  A code that cannot post as asked is refused per line (field `lines.N.vat_code`), never adjusted: a code on an account
  that takes none; on an account with its own box, any code but the account's own; a code on a line without an amount;
  a code beside lines that book the accounts it creates by hand; and a code whose basis account the kontoplan sets to
  another box or sats. With `load_names` (chart_account_names_loader), a basis account the company renamed to something
  else takes the company's own basis account, or is refused (crm#1453).

  `load_chart` (chart_vat_treatments_loader) runs only when a line carries a code."""
  typed = [{key: value for key, value in line.items() if key != "vat_code"} for line in lines]
  if all(line.get("vat_code") is None for line in lines):
    return {"ok": True, "lines": typed}

  chart = await load_chart()
  groups = _group_coded_lines(lines, chart)
  refusals = []
  for index, group in enumerate(groups):
    if group.requested is None:
      continue
    refusal = _vat_code_refusal(group, group.requested) or _basis_account_refusal(group, group.requested, chart)
    if refusal is not None:
      refusals.append(FieldIssue(field=f"lines.{index}.vat_code", en=refusal[0], sv=refusal[1]))
  if refusals:
    return {"ok": False, "refusals": refusals}

  substitutes: dict[str, str] = {}
  if load_names is not None:
    substitutes, refusals = await _renamed_basis_accounts(groups, chart, load_names)
    if refusals:
      return {"ok": False, "refusals": refusals}

  expanded = []
  for line, group in zip(typed, groups, strict=True):
    expanded.append(line)
    expanded.extend(
      {
        "account_number": substitutes.get(g["account_number"], g["account_number"]),
        "debit_amount": from_double(float(g["debit_amount"])),
        "credit_amount": from_double(float(g["credit_amount"])),
        "line_description": g["line_description"],
      }
      for g in group.generated
    )
  return {"ok": True, "lines": expanded}
