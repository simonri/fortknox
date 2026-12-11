"""The new Inkorg page's rollout (port of src/lib/inkorg/flag.ts, ported early by documents.delta.01).

The new Inkorg page (/inkorg) rolls out per company (product decision 2026-10-16). A company has one inbox, and the
menu's Inkommande row leads to it: the new page inside the rollout, the workspace (/e/general/invoice-inbox) outside
it. INKORG_V2_COMPANY_IDS (FORTKNOX_INKORG_V2_COMPANY_IDS) lists the companies (comma-separated ids, or `*` for
everyone); unset means nobody, so a deploy never moves anyone's inbox. Unlike the shared switches the ids are matched
as written.
"""

from typing import Literal

from api.common.zod import js_trim
from api.settings import settings


def inkorg_v2_rollout() -> Literal["all"] | list[str]:
  raw = js_trim(settings.INKORG_V2_COMPANY_IDS or "")
  if not raw:
    return []
  if raw == "*":
    return "all"
  return list(dict.fromkeys(part for part in (js_trim(s) for s in raw.split(",")) if part))


def is_inkorg_v2_enabled(company_id: str | None) -> bool:
  """Whether this company sees the new Inkorg page and its place in the sidebar."""
  if not company_id:
    return False
  rollout = inkorg_v2_rollout()
  return rollout == "all" or str(company_id) in rollout


# Where the inbox lives without the flag: the workspace of the invoice-inbox extension.
LEGACY_INBOX_HREF = "/e/general/invoice-inbox"

# The new page.
INKORG_HREF = "/inkorg"

# `/inkorg?view=<key>` opens that view of the list; without it, Behöver dig.
INKORG_VIEW_QUERY = "view"

# `/inkorg?fokus=<item id>` opens that document in the focus view, and `?fokus=forsta` the first one of Behöver dig.
INKORG_FOCUS_QUERY = "fokus"
INKORG_FOCUS_FIRST = "forsta"


def inbox_href(inkorg_v2_enabled: bool) -> str:
  """Where the inbox lives for a company, for anything that links to it outside the menu: the new page in the
  rollout, else the workspace, the same split the menu makes."""
  return INKORG_HREF if inkorg_v2_enabled else LEGACY_INBOX_HREF


# The words the command palette finds the inbox by, under either name. Swedish in every locale: it is what people
# type, not text on screen.
INBOX_SEARCH_KEYWORDS = (
  "inkorg inkorgen dokumentinkorg dokumentinkorgen underlag kvitto kvitton utlägg eget utlägg privat betalat fakturor saknar underlag inbox receipt expense"
)
