"""Layout shared by the K2 and K3 iXBRL documents (src/lib/bokslut/ixbrl/document/layout.ts): print CSS, contexts, the table row
primitives, page headers and the XHTML envelope. Both documents follow Bolagsverket's official examples and TILLAMPNINGSANVISNING
v1.8:
- XHTML and UTF-8, no scripts or external references, inline CSS gathered in <head>
- contexts period0/period1/..., balans0/balans1/...; unit SEK
- the presentational minus for cost rows lives OUTSIDE the fact element; `sign="-"` is reserved for values deviating from the
  concept's nature
"""

from collections.abc import Sequence
from typing import Literal, NamedTuple, TypedDict

from api.annual_report.ixbrl.document.ix import FactWriter
from api.annual_report.ixbrl.document.print_model import PrintPage
from api.annual_report.ixbrl.document.xml import el, escape_attr, escape_text, self_closing
from api.annual_report.ixbrl.entry_points import TaxonomyEntryPoint
from api.annual_report.ixbrl.k2_mapper import ConceptAmount
from api.annual_report.ixbrl.types import IxbrlArsredovisningInput, IxbrlPeriod

# Print layout (Bolagsverket asks for a clean printout with page breaks): every .ar-page starts on a new sheet, rows never split across
# sheets, and no inline styles or flexbox (TA §3.7.4-3.7.5) so their PDF converter reads the structure from plain block elements. In
# print a page has no padding under its last element: nothing but content can reach the foot of a sheet (print_model.py measures
# pages against these rules; change them together).
CSS = """\
body { font-family: 'Times New Roman', Times, serif; margin: 0 auto; max-width: 46em; color: #000; }
.ar-page { padding: 2em 2.5em; margin: 1em 0; border: 1px solid #eee; page-break-after: always; }
.ar-page-hdr { font-size: 80%; color: #333; border-bottom: 1px solid #999; margin-bottom: 1.5em; padding-bottom: 0.25em; overflow: hidden; }
.ar-page-hdr .ar-page-id { float: left; }
.ar-page-hdr .ar-page-no { float: right; }
h1 { font-size: 160%; margin: 0 0 0.5em; }
h2 { font-size: 125%; margin: 1.5em 0 0.5em; }
h3 { font-size: 105%; margin: 1.2em 0 0.4em; }
h4 { font-size: 100%; font-style: italic; font-weight: normal; margin: 1em 0 0.3em; }
p { margin: 0 0 0.8em; line-height: 1.35; }
table { width: 100%; border-collapse: collapse; margin: 0 0 1.2em; }
tr { page-break-inside: avoid; }
th, td { text-align: left; vertical-align: bottom; padding: 0.15em 0.4em 0.15em 0; font-size: 95%; }
th.indent { padding-left: 1.2em; }
th.num, td.num { text-align: right; white-space: nowrap; }
.nowrap { white-space: nowrap; }
table.ar-equity th.num { white-space: normal; }
table.ar-cols-m th, table.ar-cols-m td { font-size: 80%; }
table.ar-cols-l th, table.ar-cols-l td { font-size: 65%; }
table.ar-cols-xl th, table.ar-cols-xl td { font-size: 55%; }
tr.subtotal th, tr.subtotal td { border-top: 1px solid #000; font-weight: bold; }
tr.total th, tr.total td { border-top: 1px solid #000; border-bottom: 3px double #000; font-weight: bold; }
tr.section th { font-weight: bold; padding-top: 0.8em; }
tr.subsection th { font-style: italic; }
.ar-cert { border: 1px solid #000; padding: 1em 1.25em; margin: 1.5em 0; }
.ar-sign-name { margin-top: 2.2em; }
.ar-sign-name .sig { font-style: italic; }
@media print { .ar-page { border: none; margin: 0; padding-bottom: 0; } }"""


class Ctx(NamedTuple):
  period0: str
  period1: str | None
  balans0: str
  balans1: str | None


class YearContexts(NamedTuple):
  """The contexts of a table's two columns."""

  current: str
  previous: str | None


class GeneratedIxbrl(TypedDict):
  xhtml: str
  warnings: list[str]


def fmt_range(period: IxbrlPeriod) -> str:
  return f"{period['start']} till {period['end']}"


def period_column_label(period: IxbrlPeriod) -> str:
  """ "2025" for a calendar year, the full range for any other fiscal year."""
  start, end = period["start"], period["end"]
  calendar_year = start.endswith("-01-01") and end.endswith("-12-31") and start[:4] == end[:4]
  return end[:4] if calendar_year else fmt_range(period)


def register_contexts(writer: FactWriter, ixbrl: IxbrlArsredovisningInput) -> Ctx:
  """Declare the year and balance contexts: period0/balans0 for the year, period1/balans1 for the jämförelseår, and period2/3 and
  balans2/3 for the older flerårsöversikt columns from the explicit ranges the input aligned with the rows (never derived from the
  row count: broken fiscal years would corrupt the contexts)."""
  period, previous = ixbrl["period"], ixbrl["previous_period"]
  writer.add_duration_context("period0", period["start"], period["end"])
  writer.add_instant_context("balans0", period["end"])
  if previous:
    writer.add_duration_context("period1", previous["start"], previous["end"])
    writer.add_instant_context("balans1", previous["end"])
  # period0/period1 are registered already.
  for index, older in enumerate(ixbrl["forvaltningsberattelse"]["flerars_perioder"][2:], 2):
    writer.add_duration_context(f"period{index}", older["start"], older["end"])
    writer.add_instant_context(f"balans{index}", older["end"])
  return Ctx("period0", "period1" if previous else None, "balans0", "balans1" if previous else None)


def money_row(
  writer: FactWriter,
  label: str,
  concept: str,
  amount: ConceptAmount,
  ctx: YearContexts,
  *,
  display_minus: bool = False,
  row_class: str | None = None,
  indent: bool = False,
) -> str:
  """Two-amount row where the concept is tagged in both year columns."""
  previous = "" if amount.previous is None or ctx.previous is None else writer.money(concept, ctx.previous, amount.previous, display_minus=display_minus)
  cells = [
    el("th", {"scope": "row", "class": "indent" if indent else None}, escape_text(label)),
    num_cell(writer.money(concept, ctx.current, amount.current, display_minus=display_minus)),
    num_cell(previous),
  ]
  return el("tr", {"class": row_class}, "".join(cells))


def num_cell(content: str = "") -> str:
  return el("td", {"class": "num"}, content)


def num_head(content: str = "") -> str:
  return el("th", {"class": "num"}, content)


def section_row(label: str, level: Literal["section", "subsection"] = "section") -> str:
  return el("tr", {"class": level}, el("th", {"colspan": "3"}, escape_text(label)))


def unbroken(markup: str) -> str:
  """A date that is never divided between two lines (the converter breaks a line at a hyphen)."""
  return el("span", {"class": "nowrap"}, markup)


def _page_header(name: str, org_number: str, page: int, total: int) -> str:
  identity = escape_text(name) + self_closing("br", {}) + escape_text(org_number)
  return el("div", {"class": "ar-page-hdr"}, el("span", {"class": "ar-page-id"}, identity) + el("span", {"class": "ar-page-no"}, f"{page} ({total})"))


def assemble_xhtml(
  ixbrl: IxbrlArsredovisningInput, entry_point: TaxonomyEntryPoint, writer: FactWriter, bodies: Sequence[str | PrintPage], org_number: str
) -> str:
  """The XHTML envelope: each page gets its header, numbered by the sheet it prints on out of the document's sheets, the ix:header
  carries only the contexts and units the body used, and <head> the TA §4.3 programvara metadata."""
  name, period, programvara = ixbrl["company"]["name"], ixbrl["period"], ixbrl["programvara"]
  pages = [PrintPage(body) if isinstance(body, str) else body for body in bodies]
  sheets = sum(page.sheets for page in pages)
  sheet = 1
  page_divs: list[str] = []
  for number, page in enumerate(pages, 1):
    page_divs.append(el("div", {"class": "ar-page", "id": f"ar-page-{number}"}, _page_header(name, org_number, sheet, sheets) + "\n" + page.html))
    sheet += page.sheets

  title = f"Årsredovisning {name} {org_number} räkenskapsåret {period['start']}-{period['end']}"
  head = el(
    "head",
    {},
    "\n".join(
      [
        el("title", {}, escape_text(title)),
        '<meta http-equiv="Content-Type" content="text/html; charset=utf-8"/>',
        _meta("programvara", programvara["namn"]),
        _meta("programversion", programvara["version"]),
        el("style", {"type": "text/css"}, f"\n{CSS}\n"),
      ]
    ),
  )
  body = el("body", {}, writer.render_header() + "\n" + el("div", {"id": "wrapper"}, "\n".join(page_divs)))
  xmlns = "\n      ".join(f'xmlns:{prefix}="{escape_attr(uri)}"' for prefix, uri in entry_point.namespaces.items())
  return (
    '<?xml version="1.0" encoding="utf-8"?>\n' + f'<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="sv"\n      {xmlns}>\n' + f"{head}\n{body}\n</html>\n"
  )


def _meta(name: str, content: str) -> str:
  return self_closing("meta", {"name": name, "content": content})


def embed_kontrollsumma(xhtml: str, kontrollsumma: str, algoritm: str) -> str:
  """Insert the Bolagsverket-computed kontrollsumma meta tags into a generated document (TA §4.5.2). Run AFTER skapa-kontrollsumma: the
  checksum is computed over the file content excluding the fastställelseintyg, the signing dates and the meta tags, so adding them
  does not invalidate it."""
  meta = _meta("ixbrl.innehall.kontrollsumman", kontrollsumma) + "\n" + _meta("ixbrl.innehall.kontrollsumman.algoritm", algoritm) + "\n"
  return xhtml.replace("</head>", f"{meta}</head>", 1)
