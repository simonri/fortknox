"""The short Bolaget block of the agent briefing (port of src/lib/bolaget/briefing.ts): owners with their share of capital and
votes, the board, the VD and the firmateckning. Names only, never a personnummer. Best-effort and fail-open: None when the company
is outside the rollout, has a legal form that keeps no aktiebok, has nothing registered, or a read fails, so the briefing never
breaks on it."""

from typing import Final, TypedDict

from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.switches.bolaget_switch import is_bolaget_registers_enabled
from api.companies import entity_type
from api.corporate import service, share_register
from api.money import Number


class BriefingOwner(TypedDict):
  name: str
  capital_pct: Number
  votes_pct: Number


class BriefingBoardMember(TypedDict):
  name: str
  role: str


class BolagetBriefing(TypedDict):
  total_shares: int
  owners: list[BriefingOwner]
  board: list[BriefingBoardMember]
  ceo: str | None
  signatory_rule: str | None
  how: str


_MAX_OWNERS: Final = 10
_HOW: Final = (
  "Aktieboken: gnubok_get_share_register (as_of) and gnubok_list_share_events; roles: gnubok_list_company_roles. Stage changes with "
  + "gnubok_register_share_event or gnubok_add_company_role. A company that kept its aktiebok elsewhere enters its holdings as kind ingaende "
  + "dated the day they stood and with the share numbers that register gives, never as bildande; completes_setup on the last entry takes the "
  + "register into use. Personnummer are collected in Fortknox only, never in a call."
)


async def brief_bolaget(ctx: OperationContext) -> BolagetBriefing | None:
  if not is_bolaget_registers_enabled(str(ctx.company_id)):
    return None
  try:
    async with ctx.session.begin_nested():
      # The registers are an aktiebolag's (gate.py). For any other legal form nothing is read, and no roles are seeded from the
      # registry snapshot: the first read of the roles does that.
      if not entity_type.keeps_share_register(await entity_type.resolve_company_entity_type(ctx.session, ctx.company_id)):
        return None
      register = await share_register.load_share_register_data(ctx)
      roles = await service.load_roles(ctx)
    summary, parties = register["summary"], register["parties"]
    if summary["total_shares"] == 0 and not roles["roles"]:
      return None
    ceo = roles["ceo"]
    return {
      "total_shares": summary["total_shares"],
      "owners": [
        {
          "name": parties[h["party_id"]]["name"] if h["party_id"] in parties else "okänd",
          "capital_pct": h["capital_pct"],
          "votes_pct": h["votes_pct"],
        }
        for h in summary["holders"][:_MAX_OWNERS]
      ],
      "board": [{"name": r["party"]["name"] if r["party"] else "okänd", "role": r["label_sv"]} for r in roles["board"]],
      "ceo": ceo["party"]["name"] if ceo and ceo["party"] else None,
      "signatory_rule": roles["signatory_rule"],
      "how": _HOW,
    }
  except Exception as e:
    ctx.log.warning("[bolaget] briefing block failed", companyId=str(ctx.company_id), error=str(e))
    return None
