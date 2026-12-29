"""The checks verksamt.se and Bolagsverket apply to a cash formation, run on the founder's answers before they ever open
the e-service (port of src/lib/formation/rules.ts). Each issue names the interview step and field it belongs to and a
message code the UI translates (`formation.issues.<code>`). Errors block the package; warnings are shown but never block.

Sources (Bolagsverket and verksamt.se steps 1-4, checked 2026-11-19): a board with fewer than three members needs a
deputy; a chair only with two or more members; the name says "aktiebolag" or "AB"; the business description names the
goods or the field and holds no SNI codes, "bl.a.", "m.m." or "etc."; share capital at least 25,000 kr."""

import math
from collections.abc import Sequence
from typing import Any, Final, Literal, NotRequired, TypedDict, get_args

from api.common.invariants.org_number import org_number_key
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.corporate.formation.answers import MAX_FOUNDERS, MIN_SHARE_CAPITAL, Answers, Party, board_members, deputies, founders, persons
from api.payment_files.luhn import luhn_validate
from api.salary.personnummer import expand_personnummer_to_12, validate_personnummer

type FormationStep = Literal["company", "owners", "board", "details"]
STEPS: Final[tuple[FormationStep, ...]] = get_args(FormationStep.__value__)
type Severity = Literal["error", "warning"]


class FormationIssue(TypedDict):
  step: FormationStep
  # A field path the UI can focus: "names.0", "parties.<id>.personnummer".
  field: str
  code: str
  severity: Severity
  params: NotRequired[dict[str, str | int]]


class DescriptionIssue(TypedDict):
  code: str
  severity: Severity


class BeneficialOwner(TypedDict):
  name: str
  # Share of votes, 0-100, rounded to one decimal. One share class: votes = capital.
  percent: float
  # 'direct' through own shares, 'indirect' through a founding company.
  via: Literal["direct", "indirect"]
  throughCompany: NotRequired[str]


_FORBIDDEN_IN_DESCRIPTION = tuple(
  js_re(source, "i") for source in (r"\bbl\.?\s?a\b\.?", r"\bm\.?\s?m\b\.?", r"\betc\b\.?", r"\bbland annat\b", r"\bmed mera\b", r"\betcetera\b")
)
_VAGUE_DESCRIPTIONS = js_re(r"^(handel|konsultverksamhet|konsulttjänster|konsulting|konsult|tjänster|försäljning|it|it-tjänster|import och export)$", "i")
_COMPANY_WORD = js_re(r"\b(ab|aktiebolag|aktiebolaget)\b", "i")
_SNI_CODE = js_re(r"\b\d{5}\b")
_TRAILING_PUNCTUATION = js_re(r"[.,;:!]+$")
_NON_DIGIT = js_re(r"\D")
_SPACE = js_re(r"\s")
_SPACES = js_re(r"\s+")
_POSTAL_CODE = js_re(r"^\d{5}$")
_EMAIL = js_re(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def normalise_digits(value: str) -> str:
  return _NON_DIGIT.sub("", value)


def full_number(digits: str) -> str:
  """10 or 12 digits to the 12-digit form; anything else unchanged (and then invalid)."""
  full = expand_personnummer_to_12(digits)
  return full if full is not None else digits


def is_valid_org_number(value: str) -> bool:
  key = org_number_key(value)
  return key is not None and luhn_validate(key)


def name_has_company_word(name: str) -> bool:
  return _COMPANY_WORD.search(js_trim(name)) is not None


def check_description(description: str) -> list[DescriptionIssue]:
  text = js_trim(description)
  if not text:
    return [{"code": "description_missing", "severity": "error"}]
  out: list[DescriptionIssue] = []
  if any(pattern.search(text) for pattern in _FORBIDDEN_IN_DESCRIPTION):
    out.append({"code": "description_forbidden_words", "severity": "error"})
  if _SNI_CODE.search(text):
    out.append({"code": "description_sni_code", "severity": "error"})
  bare = js_trim(_TRAILING_PUNCTUATION.sub("", text))
  if _VAGUE_DESCRIPTIONS.search(bare):
    out.append({"code": "description_vague", "severity": "error"})
  elif len(_SPACES.split(bare)) < 4:
    out.append({"code": "description_short", "severity": "warning"})
  return out


def _party_share_of(a: Answers, p: Party) -> float:
  total = sum(f["shares"] for f in founders(a))
  return p["shares"] / total if total > 0 else 0


def beneficial_owners(a: Answers) -> list[BeneficialOwner]:
  """Beneficial owners as far as the answers show them: anyone holding more than 25 percent of the votes, directly or
  through a founding company. Close family holdings count together under the law; the interview asks about that in its
  help text, it cannot see it in the numbers."""
  out: list[BeneficialOwner] = []
  for f in founders(a):
    share = _party_share_of(a, f)
    if share <= 0.25:
      continue
    percent = math.floor(share * 1000 + 0.5) / 10
    if f["type"] == "person":
      out.append({"name": f["name"], "percent": percent, "via": "direct"})
    else:
      out.extend({"name": name, "percent": percent, "via": "indirect", "throughCompany": f["name"]} for name in f["controlledBy"] if js_trim(name))
  return out


class _Issues:
  def __init__(self) -> None:
    self.found: list[FormationIssue] = []

  def push(self, step: FormationStep, field: str, code: str, severity: Severity = "error", params: dict[str, str | int] | None = None) -> None:
    issue: FormationIssue = {"step": step, "field": field, "code": code, "severity": severity}
    if params is not None:
      issue["params"] = params
    self.found.append(issue)


def _check_company(a: Answers, issues: _Issues) -> None:
  names = [js_trim(n) for n in a["names"]]
  given = [n for n in names if n]
  if not given:
    issues.push("company", "names.0", "name_missing")
  for i, name in enumerate(names):
    if name and not name_has_company_word(name):
      issues.push("company", f"names.{i}", "name_needs_ab")
  if len({n.lower() for n in given}) != len(given):
    issues.push("company", "names", "name_duplicate", "warning")
  if len(given) == 1:
    issues.push("company", "names", "name_only_one", "warning")
  for d in check_description(a["description"]):
    issues.push("company", "description", d["code"], d["severity"])
  if not a["seat"]:
    issues.push("company", "seat", "seat_missing")
  address = a["address"]
  if not address["street"]:
    issues.push("company", "address.street", "address_missing")
  postal_digits = normalise_digits(address["postalCode"])
  if not _POSTAL_CODE.search(postal_digits) or postal_digits != _SPACE.sub("", address["postalCode"]):
    issues.push("company", "address.postalCode", "postal_code_invalid")
  if not address["city"]:
    issues.push("company", "address.city", "city_missing")


def _check_person_number(p: Party, seen: set[str], issues: _Issues) -> None:
  field = f"parties.{p['id']}.personnummer"
  step: FormationStep = "owners" if p["shares"] > 0 else "board"
  digits = normalise_digits(p["personnummer"])
  if not digits:
    # With the last four digits: sealed on an earlier save, where it was validated.
    if not p.get("personnummerLast4"):
      issues.push(step, field, "personnummer_missing", params={"name": p["name"]})
    return
  full = full_number(digits)
  if not validate_personnummer(full)["valid"]:
    issues.push(step, field, "personnummer_invalid", params={"name": p["name"]})
  elif full in seen:
    issues.push("owners", field, "personnummer_duplicate", params={"name": p["name"]})
  else:
    seen.add(full)


def _check_owners(a: Answers, issues: _Issues) -> None:
  capital = a["capital"]
  owners = founders(a)
  if not owners:
    issues.push("owners", "parties", "founder_missing")
  if len(owners) > MAX_FOUNDERS:
    issues.push("owners", "parties", "too_many_founders", params={"max": MAX_FOUNDERS})
  if capital["amount"] < MIN_SHARE_CAPITAL:
    issues.push("owners", "capital.amount", "capital_below_minimum", params={"min": MIN_SHARE_CAPITAL})
  subscribed = sum(f["shares"] for f in owners)
  if owners and subscribed != capital["shares"]:
    issues.push("owners", "capital.shares", "shares_do_not_add_up", params={"subscribed": subscribed, "total": capital["shares"]})

  seen: set[str] = set()
  for p in a["parties"]:
    if not (p["shares"] > 0 or (p["type"] == "person" and p["roles"])):
      continue
    if not p["name"]:
      issues.push("owners" if p["shares"] > 0 else "board", f"parties.{p['id']}.name", "party_name_missing")
    if p["type"] == "person":
      _check_person_number(p, seen, issues)
      continue
    if not is_valid_org_number(p["orgNumber"]):
      issues.push("owners", f"parties.{p['id']}.orgNumber", "org_number_invalid", params={"name": p["name"]})
    if not any(js_trim(s) for s in p["signatories"]):
      issues.push("owners", f"parties.{p['id']}.signatories", "company_signatory_missing", params={"name": p["name"]})
    if _party_share_of(a, p) > 0.25 and not any(js_trim(s) for s in p["controlledBy"]):
      issues.push("owners", f"parties.{p['id']}.controlledBy", "company_controller_missing", params={"name": p["name"]})


def _check_board(a: Answers, issues: _Issues) -> None:
  members = board_members(a)
  if not members:
    issues.push("board", "roles", "board_member_missing")
  if 0 < len(members) < 3 and not deputies(a):
    issues.push("board", "roles", "deputy_required")
  chairs = [p for p in persons(a) if "ordforande" in p["roles"]]
  if len(chairs) > 1:
    issues.push("board", "roles", "chair_only_one")
  if len(chairs) == 1 and len(members) < 2:
    issues.push("board", "roles", "chair_needs_two_members")
  if any("ledamot" not in c["roles"] for c in chairs):
    issues.push("board", "roles", "chair_must_be_member")
  if any("ledamot" in p["roles"] and "suppleant" in p["roles"] for p in persons(a)):
    issues.push("board", "roles", "member_and_deputy")
  if len([p for p in persons(a) if "vd" in p["roles"]]) > 1:
    issues.push("board", "roles", "vd_only_one")
  if a["signatoryRule"] == "board_or_two" and len(members) < 2:
    issues.push("board", "signatoryRule", "signatory_two_needs_two_members")
  if a["auditor"]["has"] and not a["auditor"]["name"]:
    issues.push("board", "auditor.name", "auditor_name_missing")


def _check_details(a: Answers, issues: _Issues) -> None:
  contact: dict[str, Any] = a["contact"]
  if not contact["name"]:
    issues.push("details", "contact.name", "contact_name_missing")
  if not _EMAIL.search(contact["email"]):
    issues.push("details", "contact.email", "contact_email_invalid")
  if len(normalise_digits(contact["phone"])) < 7:
    issues.push("details", "contact.phone", "contact_phone_invalid")
  if a["companyEmail"] and not _EMAIL.search(a["companyEmail"]):
    issues.push("company", "companyEmail", "company_email_invalid")
  if not a["bank"]:
    issues.push("details", "bank", "bank_missing", "warning")


def check_answers(a: Answers) -> list[FormationIssue]:
  issues = _Issues()
  _check_company(a, issues)
  _check_owners(a, issues)
  _check_board(a, issues)
  _check_details(a, issues)
  return issues.found


def blocking_issues(a: Answers) -> list[FormationIssue]:
  return [i for i in check_answers(a) if i["severity"] == "error"]


def issues_for_step(issues: Sequence[FormationIssue], step: FormationStep) -> list[FormationIssue]:
  return [i for i in issues if i["step"] == step]
