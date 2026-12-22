# ruff: noqa: E501 (the query regexes are kept whole, as in the TS)
"""The SCB SokPaVar client (port of src/lib/parties/scb/client.ts, ported early by parties.api.01).

The wire format of the current SokPaVar API, checked by Accounted against the live service on 2026-09-03. A search is
a list of variable filters; an identity lookup is one filter on "OrgNr (10 siffror)" with operator ArLikaMed, and
without Företagsstatus/Registreringsstatus so a deregistered company is still returned. The row comes back with every
purchased column, codes and texts side by side.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants import is_legal_person_org_number, org_number_key
from api.common.js_regex import js_re
from api.common.observability.redact import iso_string
from api.common.zod import js_trim
from api.parties.collation import sv_key
from api.parties.scb.config import ScbConfig
from api.parties.scb.map import ScbCompanyRow, ScbFact, facts_from_scb_company, js_string
from api.parties.scb.org_number import to_pe_org_nr
from api.parties.scb.transport import Method, scb_json

SCB_ORG_VARIABLE = "OrgNr (10 siffror)"

type SearchMode = Literal["starts_with", "contains"]


@dataclass(frozen=True, slots=True)
class ScbLookupResult:
  found: bool
  facts: list[ScbFact]
  pe_org_nr: str = ""
  row: ScbCompanyRow | None = None
  fetched_at: str = ""


@dataclass(frozen=True, slots=True)
class ScbCandidate:
  org_number: str
  name: str
  city: str | None
  # SCB's legal form code ("49" övriga aktiebolag, "10" enskild näringsidkare).
  legal_form_code: str | None
  # SCB's own status text; active is Företagsstatus code 1.
  active: bool
  industry: str | None = None
  legal_form: str | None = None
  status: str | None = None

  def to_dict(self) -> dict[str, Any]:
    return {
      "orgNumber": self.org_number,
      "name": self.name,
      "city": self.city,
      "industry": self.industry,
      "legalForm": self.legal_form,
      "legalFormCode": self.legal_form_code,
      "status": self.status,
      "active": self.active,
    }


@dataclass(frozen=True, slots=True)
class ScbSearchResult:
  candidates: list[ScbCandidate]
  truncated: bool
  query: str = ""
  # How SCB was asked: a prefix match first, a contains match as fallback.
  mode: SearchMode = "starts_with"
  # Rows the picker can offer (SCB's count minus natural persons and estates).
  total: int = 0

  def to_dict(self) -> dict[str, Any]:
    return {"query": self.query, "mode": self.mode, "total": self.total, "truncated": self.truncated, "candidates": [c.to_dict() for c in self.candidates]}


# Candidates shown per search; SCB can return thousands for a short word.
SCB_SEARCH_CAP = 25
# Legal forms never offered in the picker: natural persons and estates.
_NON_COMPANY_LEGAL_FORMS = frozenset({"10", "91"})
# SCB legal form code for a natural person running a business (enskild näringsidkare).
SCB_LEGAL_FORM_SOLE_TRADER = "10"

_QUERY_PREFIX = js_re(
  r"^(levfakt|levfkt|lev\.?fakt\.?|leverantörsfaktura från\s*\d*|leverantörsfaktura|levbet\.?|kundbet\.?|kundfaktura|faktura från|faktura|kvitto|utgift|inköp)\s+",
  "i",
)
_QUERY_PUNCT = js_re(r"[(),]", "g")
_QUERY_NUMBERS = js_re(r"\b\d{1,6}\b", "g")
_QUERY_LEGAL_FORM = js_re(r"(\s+(?:ab|aktiebolag|hb|kb|publ|\(publ\)))+\.?\s*$", "i")
_SPACES = js_re(r"\s+", "g")
_NON_DIGIT = js_re(r"[^0-9]", "g")


def _utf16_len(s: str) -> int:
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


def name_query(raw: str) -> str:
  """What we send SCB for a name: the AP prefix, supplier numbers and a trailing legal form are noise ("Levfakt Telia
  Sverige AB (17)" becomes "Telia Sverige"). SCB's name filter refuses an apostrophe."""
  s = _QUERY_PREFIX.sub("", raw, count=1)
  s = _QUERY_PUNCT.sub(" ", s)
  s = _QUERY_NUMBERS.sub(" ", s)
  s = _QUERY_LEGAL_FORM.sub("", s, count=1)
  s = s.replace("'", "")
  return js_trim(_SPACES.sub(" ", s))


def name_search_body(query: str, mode: SearchMode) -> dict[str, Any]:
  return {
    "Variabler": [{"Variabel": "Namn", "Operator": "BorjarPa" if mode == "starts_with" else "Innehaller", "Varde1": query, "Varde2": ""}],
    "Kategorier": [],
  }


def identity_lookup_body(org_number10: str) -> dict[str, Any]:
  return {"Variabler": [{"Variabel": SCB_ORG_VARIABLE, "Operator": "ArLikaMed", "Varde1": org_number10, "Varde2": ""}], "Kategorier": []}


def _row_str(row: ScbCompanyRow, k: str) -> str | None:
  v = row.get(k)
  t = "" if v is None else js_trim(js_string(v))
  return None if t == "" else t


def _candidate_from(row: ScbCompanyRow, include_sole_traders: bool) -> ScbCandidate | None:
  org = _NON_DIGIT.sub("", js_string(row.get("OrgNr") if row.get("OrgNr") is not None else ""))
  legal_form_code = js_trim(js_string(row.get("Juridisk form, kod") if row.get("Juridisk form, kod") is not None else ""))
  if len(org) != 10:
    return None
  if legal_form_code in _NON_COMPANY_LEGAL_FORMS and not (include_sole_traders and legal_form_code == SCB_LEGAL_FORM_SOLE_TRADER):
    return None
  status_code = row.get("Företagsstatus, kod")
  return ScbCandidate(
    org_number=org,
    name=_row_str(row, "Företagsnamn") or org,
    city=_row_str(row, "PostOrt"),
    industry=_row_str(row, "Bransch_1"),
    legal_form=_row_str(row, "Juridisk form"),
    legal_form_code=legal_form_code or None,
    status=_row_str(row, "Företagsstatus"),
    active=js_trim(js_string(status_code if status_code is not None else "")) == "1",
  )


def _js_number(v: Any) -> float:
  """Number(v) || 0 for the count SCB answers (a JSON number or a numeric string)."""
  if isinstance(v, bool):
    return float(v)
  if isinstance(v, int | float):
    return float(v) if v == v else 0.0
  if isinstance(v, str):
    s = js_trim(v)
    if s == "":
      return 0.0
    try:
      n = float(s)
    except ValueError:
      return 0.0
    return 0.0 if n != n else n
  return 0.0


type Json = Callable[[ScbConfig, Method, str, Any], Awaitable[Any]]
type Collate = Callable[[list[str]], Awaitable[Callable[[str], int]]]


@dataclass(slots=True)
class ScbClient:
  config: ScbConfig
  json: Json = field(default=scb_json)
  # localeCompare(..., 'sv'): the ICU ranks of the candidate names (api.parties.collation).
  session: AsyncSession | None = None

  async def variables(self) -> Any:
    return await self.json(self.config, "GET", "/api/Je/Variabler", None)

  async def categories(self) -> Any:
    return await self.json(self.config, "GET", "/api/Je/KategorierMedKodtabeller", None)

  async def lookup_by_org_number(self, org_number: str) -> ScbLookupResult:
    org10 = org_number_key(org_number)
    if org10 is None or not is_legal_person_org_number(org_number):
      raise ValueError("SCB-uppslag görs bara på organisationsnummer för juridiska personer.")
    pe_org_nr = to_pe_org_nr(org10)
    fetched_at = iso_string(datetime.now(UTC))
    rows = await self.json(self.config, "POST", "/api/Je/HamtaForetag", identity_lookup_body(org10))
    found_row: ScbCompanyRow | None = None
    for r in rows if isinstance(rows, list) else []:
      raw = r.get("OrgNr") if r.get("OrgNr") is not None else r.get("PeOrgNr")
      if _NON_DIGIT.sub("", js_string(raw if raw is not None else "")).endswith(org10):
        found_row = r
        break
    return ScbLookupResult(
      found=found_row is not None, pe_org_nr=pe_org_nr, row=found_row, facts=facts_from_scb_company(found_row) if found_row else [], fetched_at=fetched_at
    )

  async def search_by_name(self, raw: str, *, include_sole_traders: bool = False) -> ScbSearchResult:
    query = name_query(raw)
    if _utf16_len(query) < 2:
      return ScbSearchResult(query=query, mode="starts_with", total=0, truncated=False, candidates=[])

    # Count first: a short word can match thousands and we never pull those.
    async def run(mode: SearchMode) -> ScbSearchResult:
      body = name_search_body(query, mode)
      counted = _js_number(await self.json(self.config, "POST", "/api/Je/RaknaForetag", body))
      total: int | float = int(counted) if counted.is_integer() else counted
      if total == 0:
        return ScbSearchResult(query=query, mode=mode, total=total, truncated=False, candidates=[])
      if total > SCB_SEARCH_CAP * 4:
        return ScbSearchResult(query=query, mode=mode, total=total, truncated=True, candidates=[])
      rows = await self.json(self.config, "POST", "/api/Je/HamtaForetag", body)
      every = [c for c in (_candidate_from(r, include_sole_traders) for r in (rows if isinstance(rows, list) else [])) if c is not None]
      # Active companies first, then by name; the cap keeps the picker a picker.
      rank = await sv_key([c.name for c in every], self.session)
      every.sort(key=lambda c: (-int(c.active), rank(c.name)))
      # total is what the picker can offer: SCB's count minus the natural persons and estates we never show.
      return ScbSearchResult(query=query, mode=mode, total=len(every), truncated=len(every) > SCB_SEARCH_CAP, candidates=every[:SCB_SEARCH_CAP])

    first = await run("starts_with")
    if first.total > 0 or first.truncated or _utf16_len(query) < 4:
      return first
    return await run("contains")


def create_scb_client(config: ScbConfig, *, json: Json | None = None, session: AsyncSession | None = None) -> ScbClient:
  return ScbClient(config=config, session=session) if json is None else ScbClient(config=config, json=json, session=session)
