"""Startsida: the page a person lands on in a company when nothing asked for another one (src/lib/company/start-page.ts,
tenancy.api.06). Chosen per person and per company, stored in user_preferences.ui_state.start_page (company id ->
start page id).

Brought forward by auth.delta.02 because /user/preferences and /user/ui-state read and validate the stored map: the
page list and the defensive read only (RULINGS 1 values, plus the pure stored_start_pages, DECISIONS 2026-12-05).
tenancy.api.06 ports the rest of start-page.ts here (startPageOpens, startPageFor, isStartPagePath).
"""

from dataclasses import dataclass
from typing import Literal

type StartPageId = Literal["todo", "bookkeeping", "to_book", "supplier_invoices", "invoices", "reports"]


@dataclass(frozen=True, slots=True)
class StartPage:
  id: StartPageId
  path: str
  label_key: str


# The pages a person can start on, each the page its area's menu button opens, and the nav label it goes by.
START_PAGES: tuple[StartPage, ...] = (
  StartPage("todo", "/", "v2_todo"),
  StartPage("bookkeeping", "/bookkeeping", "bookkeeping"),
  StartPage("to_book", "/att-bokfora", "v3_to_book"),
  StartPage("supplier_invoices", "/supplier-invoices", "supplier_invoices"),
  StartPage("invoices", "/invoices", "invoices"),
  StartPage("reports", "/reports/resultatrapport", "reports"),
)

START_PAGE_IDS: tuple[StartPageId, ...] = tuple(page.id for page in START_PAGES)


def stored_start_pages(value: object) -> dict[str, StartPageId]:
  """The stored map read defensively out of the jsonb bag: company id -> a known start page id."""
  if not isinstance(value, dict):
    return {}
  return {company_id: page_id for company_id, page_id in value.items() if isinstance(company_id, str) and page_id in START_PAGE_IDS}
