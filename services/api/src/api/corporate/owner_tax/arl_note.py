"""The annual report note on loans and security to the board and the VD (ÅRL 5:18, which ÅRL 5:1 applies to smaller companies too;
port of src/lib/bolaget/owner-tax/arl-note.ts). From the owner loan register: the loans the company gave, and the security it put up,
for a board member or suppleant, or the VD or vice VD, owed on the balance day, per category, with the interest and the main terms. No
names: the note gives amounts per category.

Exposed for the årsredovisning to read (loans_view.load_board_loans_note); it is not wired into the årsredovisning builder yet, as in
Accounted."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Final, Literal, TypedDict

from api.common.format import intl_decimal
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.corporate.owner_tax.types import LoanKind
from api.money import Number, round_ore, sum_ore

type BoardNoteCategory = Literal["board", "ceo"]


class BoardNoteItem(TypedDict):
  kind: LoanKind
  # Owed (loan) or secured (security) on the balance day.
  amount: Decimal
  interest_rate: Decimal | None
  terms: str | None


class BoardNoteLoan(BoardNoteItem):
  category: BoardNoteCategory


class BoardNoteCategoryTotals(TypedDict):
  category: BoardNoteCategory
  label_sv: str
  loans_total: Decimal
  securities_total: Decimal
  items: list[BoardNoteItem]


class BoardLoansNote(TypedDict):
  balance_date: str
  # False when the company has no such loan or security: no note is needed.
  applicable: bool
  heading_sv: str
  categories: list[BoardNoteCategoryTotals]
  text_sv: str | None


_CATEGORY_LABELS_SV: Final[dict[BoardNoteCategory, str]] = {
  "board": "styrelseledamöter och styrelsesuppleanter",
  "ceo": "verkställande direktör och vice verkställande direktör",
}
BOARD_LOANS_NOTE_HEADING_SV: Final = "Lån, säkerheter och ansvarsförbindelser till förmån för styrelseledamöter och verkställande direktör"
_WHITESPACE = js_re(r"\s+")


def _kr(n: Number) -> str:
  return f"{intl_decimal(n, maximum_fraction_digits=0).replace(chr(0xA0), ' ')} kr"


def _pct(n: Number) -> str:
  return f"{intl_decimal(n, maximum_fraction_digits=2)} %"


def _category_totals(category: BoardNoteCategory, loans: Sequence[BoardNoteLoan]) -> BoardNoteCategoryTotals:
  items = [loan for loan in loans if loan["category"] == category and loan["amount"] > 0]
  return {
    "category": category,
    "label_sv": _CATEGORY_LABELS_SV[category],
    "loans_total": sum_ore(i["amount"] for i in items if i["kind"] == "loan"),
    "securities_total": sum_ore(i["amount"] for i in items if i["kind"] == "security"),
    "items": [{"kind": i["kind"], "amount": round_ore(i["amount"]), "interest_rate": i["interest_rate"], "terms": i["terms"]} for i in items],
  }


def _loan_text(item: BoardNoteItem) -> str:
  parts = [f"räntesats {_pct(item['interest_rate'])}" if item["interest_rate"] is not None else "ingen avtalad ränta"]
  if item["terms"]:
    parts.append(f"villkor: {js_trim(_WHITESPACE.sub(' ', item['terms'])).removesuffix('.')}")
  return f"{_kr(item['amount'])} ({', '.join(parts)})"


def _sentences(balance_date: str, c: BoardNoteCategoryTotals) -> list[str]:
  out = []
  if c["loans_total"] > 0:
    terms = "; ".join(_loan_text(i) for i in c["items"] if i["kind"] == "loan")
    out.append(f"Per {balance_date} har bolaget lämnat lån till {c['label_sv']} med sammanlagt {_kr(c['loans_total'])}: {terms}.")
  if c["securities_total"] > 0:
    out.append(f"Bolaget har ställt säkerhet för {c['label_sv']} med sammanlagt {_kr(c['securities_total'])}.")
  return out


def build_board_loans_note(balance_date: str, loans: Sequence[BoardNoteLoan]) -> BoardLoansNote:
  categories = [totals for category in _CATEGORY_LABELS_SV if (totals := _category_totals(category, loans))["items"]]
  return {
    "balance_date": balance_date,
    "applicable": bool(categories),
    "heading_sv": BOARD_LOANS_NOTE_HEADING_SV,
    "categories": categories,
    "text_sv": " ".join(sentence for c in categories for sentence in _sentences(balance_date, c)) if categories else None,
  }
