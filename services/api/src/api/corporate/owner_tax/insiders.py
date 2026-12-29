"""Who is in the låneförbud circle on a given day, from the registers (port of src/lib/bolaget/owner-tax/insiders.ts): holders (aktiebok,
with their share of the capital), board members and suppleanter, the VD and vice VD (company_roles). Loaded once and replayed per day, so a
page of loans costs one read of each register."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from typing import Final, TypedDict

from api.bookkeeping.fiscal_year_service import OperationContext
from api.corporate import register_state, share_register
from api.corporate.owner_tax import repository
from api.corporate.register_state import ShareRegisterError
from api.corporate.roles import active_on
from api.corporate.types import CompanyRoleKind
from api.money import round_ore

# The board for the låneförbud: ordinarie ledamöter and, conservatively, suppleanter.
_BOARD_ROLES: Final[tuple[CompanyRoleKind, ...]] = ("styrelseordforande", "styrelseledamot", "styrelsesuppleant")
# The VD for the låneförbud and the ÅRL 5:18 note: the VD and, conservatively, the vice VD.
_CEO_ROLES: Final[tuple[CompanyRoleKind, ...]] = ("vd", "vice_vd")


@dataclass(frozen=True, slots=True)
class InsiderSnapshot:
  # Share of the capital in percent per holder.
  holders: dict[str, Decimal]
  board: frozenset[str]
  ceo: frozenset[str]


type InsiderTimeline = Callable[[str], InsiderSnapshot]


async def load_insider_timeline(ctx: OperationContext) -> InsiderTimeline:
  events = await share_register.load_share_events(ctx.session, ctx.company_id)
  classes = await share_register.load_share_classes(ctx.session, ctx.company_id)
  roles = await repository.role_periods(ctx.session, ctx.company_id)

  def holders_on(day: str) -> dict[str, Decimal]:
    try:
      summary = register_state.summarize_holdings(register_state.replay_share_register(events, day)["ranges"], classes)
    except ShareRegisterError:
      # An aktiebok whose history does not replay holds nobody for this check; the aktiebok page names what is wrong with it.
      return {}
    return {h["party_id"]: round_ore(h["capital_pct"]) for h in summary["holders"]}

  @cache
  def snapshot(day: str) -> InsiderSnapshot:
    active = [r for r in roles if active_on(r, day)]
    return InsiderSnapshot(
      holders=holders_on(day),
      board=frozenset(r["party_id"] for r in active if r["role"] in _BOARD_ROLES),
      ceo=frozenset(r["party_id"] for r in active if r["role"] in _CEO_ROLES),
    )

  return snapshot


class InsiderFacts(TypedDict):
  holder_capital_pct: Decimal | None
  is_board: bool
  is_ceo: bool


def insider_facts(timeline: InsiderTimeline, party_id: str, days: Sequence[str]) -> InsiderFacts:
  """The party's links on any of the days: the largest holding, and board or VD on any of them."""
  snapshots = [timeline(day) for day in days]
  return {
    "holder_capital_pct": max((s.holders[party_id] for s in snapshots if party_id in s.holders), default=None),
    "is_board": any(party_id in s.board for s in snapshots),
    "is_ceo": any(party_id in s.ceo for s in snapshots),
  }
