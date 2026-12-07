"""Startsida (port of src/lib/company/start-page.ts, ported early by tenancy.delta.07 for the post-login landing): the
page a person lands on in a company when nothing asked for another one, after signing in (api.companies.landing) and
after switching company. An explicit destination (a `next` or `returnTo`, a deep link, a switch made for a given page)
still goes first: the callers ask for the start page only when they would have landed on '/'.

Chosen per person and per company under Inställningar > Ditt konto, stored in user_preferences.ui_state.start_page
(company id -> start page id). No choice is Att göra ('/'), the landing from before the choice existed.
"""

from dataclasses import dataclass
from typing import Literal, TypeGuard, get_args

from api.auth.invoicer_role import is_invoicer_page_path, is_invoicer_role

type StartPageId = Literal["todo", "bookkeeping", "to_book", "supplier_invoices", "invoices", "reports"]
type StartPagePath = Literal["/", "/bookkeeping", "/att-bokfora", "/supplier-invoices", "/invoices", "/reports/resultatrapport"]


@dataclass(frozen=True, slots=True)
class StartPage:
  id: StartPageId
  path: StartPagePath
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

START_PAGE_IDS: tuple[StartPageId, ...] = get_args(StartPageId.__value__)

# Att göra: where a person lands without a choice, and wherever a choice cannot be used.
DEFAULT_START_PAGE: StartPage = START_PAGES[0]


@dataclass(frozen=True, slots=True)
class StartPageContext:
  """What decides whether a person can open a start page in the active company."""

  role: str | None
  booking_screen_enabled: bool


def _is_start_page_id(value: object) -> TypeGuard[StartPageId]:
  return isinstance(value, str) and value in START_PAGE_IDS


def start_page_opens(page_id: StartPageId, ctx: StartPageContext) -> bool:
  """Can this person open this start page? Att göra always; any other page needs a known role, the invoicing role
  only its own pages, and Att bokföra the booking screen rollout."""
  if page_id == DEFAULT_START_PAGE.id:
    return True
  if not ctx.role:
    return False
  page = next((p for p in START_PAGES if p.id == page_id), None)
  if page is None:
    return False
  if is_invoicer_role(ctx.role) and not is_invoicer_page_path(page.path):
    return False
  return not (page_id == "to_book" and not ctx.booking_screen_enabled)


def start_page_for(choices: object, company_id: str | None, ctx: StartPageContext) -> StartPage:
  """The start page for a person in a company: their choice there when it is a known page they can open, else Att
  göra."""
  if not company_id or not choices or not isinstance(choices, dict):
    return DEFAULT_START_PAGE
  choice = choices.get(company_id)
  if not _is_start_page_id(choice) or not start_page_opens(choice, ctx):
    return DEFAULT_START_PAGE
  return next((page for page in START_PAGES if page.id == choice), DEFAULT_START_PAGE)


def is_start_page_path(value: object) -> TypeGuard[StartPagePath]:
  """A start page's path, for a landing that must never go anywhere else."""
  return isinstance(value, str) and any(page.path == value for page in START_PAGES)


def stored_start_pages(value: object) -> dict[str, StartPageId]:
  """The stored choices (ui_state.start_page), keeping only known start page ids."""
  if not value or not isinstance(value, dict):
    return {}
  return {str(company_id): page_id for company_id, page_id in value.items() if _is_start_page_id(page_id)}
