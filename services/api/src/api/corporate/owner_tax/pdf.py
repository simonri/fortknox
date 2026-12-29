"""The K10 underlag for one delägare and the special list of loans under an exception (ABL 21:10) as PDFs (port of
src/lib/bolaget/owner-tax/pdf.tsx). Swedish only, like every document for Skatteverket or the company's records. Masked identities only:
the owner files K10 with their own personnummer."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Literal, TypedDict

from api.common.format import intl_decimal
from api.common.pdf.render import render_html, render_pdf
from api.corporate.pdf_data import PdfCompany, company_line
from api.money import Number

_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
_K10_TEMPLATE: Final = "corporate/k10_underlag.html"
_SPECIAL_LIST_TEMPLATE: Final = "corporate/special_list.html"
# The lines set apart in bold: the totals the K10 carries forward.
_TOTAL_KEYS: Final = frozenset({"wage_space", "annual_limit", "total_limit", "saved_space_carried_forward"})


class K10PdfData(TypedDict):
  company: PdfCompany
  # What k10.load_k10_year answers, and one of its owners.
  year: Mapping[str, Any]
  owner: Mapping[str, Any]
  generated_at: str


class SpecialListPdfData(TypedDict):
  company: PdfCompany
  year: int
  # What loans_view.special_list answers.
  rows: Sequence[Mapping[str, Any]]
  generated_at: str


def _number(n: Number) -> str:
  return intl_decimal(n, maximum_fraction_digits=2).replace("\u00a0", " ")


def _amount(n: Number, unit: Literal["sek", "percent"]) -> str:
  return f"{_number(n)} {'%' if unit == 'percent' else 'kr'}"


def _context(data: K10PdfData | SpecialListPdfData) -> dict[str, Any]:
  return {"data": data, "company_line": company_line(data["company"]), "number": _number, "amount": _amount, "total_keys": _TOTAL_KEYS}


def render_k10_underlag_html(data: K10PdfData) -> str:
  return render_html(_K10_TEMPLATE, _context(data), [_TEMPLATES_DIR])


async def render_k10_underlag_pdf(data: K10PdfData) -> bytes:
  return await render_pdf(_K10_TEMPLATE, _context(data), [_TEMPLATES_DIR])


def render_special_list_html(data: SpecialListPdfData) -> str:
  return render_html(_SPECIAL_LIST_TEMPLATE, _context(data), [_TEMPLATES_DIR])


async def render_special_list_pdf(data: SpecialListPdfData) -> bytes:
  return await render_pdf(_SPECIAL_LIST_TEMPLATE, _context(data), [_TEMPLATES_DIR])
