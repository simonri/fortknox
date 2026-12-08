"""Port of Accounted's src/lib/navigation/nav-rollouts.ts (web_shell.api.02, ported early by web_shell.delta.01).

The per-company page rollouts the menu reads, resolved in one place: the Dokument section, the Agenter page, the new
Inkorg page and Autogiro, plus the Signeringar page, which follows the signing rollout, and the built-in chat, which
follows the installation's own switch and its list of companies that keep it. The dashboard layout hands them to the
sidebar and the assistant's UI map reads them for its prompt, so the two cannot disagree about where a page is. Each
flag stays in the block that owns its page; this composition layer only gathers them.

A flag whose owner has not been ported yet raises PortStub; `nav_rollouts` then answers that flag's default (a
rollout off, the chat row shown, as ASSISTANT_CHAT_ENABLED is on unless switched off), so the menu renders before
every owner has landed.
"""

from collections.abc import Callable
from typing import TypedDict

from api.agent import service as agent_service
from api.arkiv import service as arkiv_service
from api.common import env_switches
from api.common.dates import today_iso_stockholm
from api.common.port_stub import PortStub
from api.documents import inkorg_flag
from api.invoices import rollouts as invoice_rollouts
from api.signing import switched_on as signing


class NavRollouts(TypedDict):
  """Pick<NavGateContext, ...> of the rollout flags (lib/navigation/nav-gates.ts)."""

  arkivEnabled: bool
  arkivBrainEnabled: bool
  agentsEnabled: bool
  inkorgV2Enabled: bool
  bookingScreenEnabled: bool
  autogiroEnabled: bool
  signingEnabled: bool
  bolagetEnabled: bool
  bolagetMoneyEnabled: bool
  commitmentsEnabled: bool
  companyQuestionsEnabled: bool
  agentPictureEnabled: bool
  assistantChatEnabled: bool


def _flag(read: Callable[[], bool], default: bool) -> bool:
  try:
    return read()
  except PortStub:
    return default


def nav_rollouts(company_id: str | None, *, bolaget_registers: bool = False) -> NavRollouts:
  """`bolaget_registers`: the company row's `bolaget_registers_enabled` (a company set up from a formation), which
  opens the register rows outside the Bolaget rollout, as BOLAGET_REGISTERS_COMPANY_IDS does for the companies it
  names."""
  return {
    "arkivEnabled": _flag(lambda: arkiv_service.is_arkiv_section_enabled(company_id), False),
    # The Fakta view of the wiki: where Arkiv reads the documents.
    "arkivBrainEnabled": bool(company_id) and _flag(lambda: arkiv_service.is_arkiv_brain_enabled(company_id), False),
    "agentsEnabled": _flag(lambda: agent_service.is_agents_page_enabled(company_id), False),
    "inkorgV2Enabled": _flag(lambda: inkorg_flag.is_inkorg_v2_enabled(company_id), False),
    # Att bokföra and the booking screen (BOOKING_SCREEN_COMPANY_IDS).
    "bookingScreenEnabled": _flag(lambda: env_switches.is_booking_screen_enabled(company_id), False),
    "autogiroEnabled": _flag(lambda: invoice_rollouts.is_autogiro_enabled(company_id), False),
    # Synchronous (the rollout and the BankID flag); the provider and the plan are resolved per request by GET
    # /api/signing/availability, which the page's actions follow.
    "signingEnabled": _flag(lambda: signing.signing_switched_on(company_id), False),
    # The Bolaget section (Aktiebok, Styrelse och firmateckning).
    "bolagetEnabled": _flag(lambda: env_switches.is_bolaget_registers_enabled(company_id), False) or bolaget_registers,
    # Möten, Kapital, Ägarskatt: the rollout alone.
    "bolagetMoneyEnabled": _flag(lambda: env_switches.is_bolaget_enabled(company_id), False),
    # Avtal och åtaganden (Bolaget rollout, BOLAGET_COMPANY_IDS).
    "commitmentsEnabled": _flag(lambda: env_switches.commitments_enabled_for(company_id), False),
    # The question list (COMPANY_QUESTIONS_COMPANY_IDS): the Frågor row under Att göra.
    "companyQuestionsEnabled": _flag(lambda: env_switches.is_company_questions_enabled(company_id), False),
    # The agent picture (AGENT_PICTURE_COMPANY_IDS): the Agenter area's rows.
    "agentPictureEnabled": _flag(lambda: env_switches.is_agent_picture_enabled(company_id), False),
    # The Chatt row (ASSISTANT_CHAT_ENABLED): there until the chat is gone for every company. Switched off, it leads a
    # company that keeps the chat (ASSISTANT_CHAT_COMPANY_IDS) to the chat and every other company to the page that
    # says what took its place.
    "assistantChatEnabled": _flag(lambda: env_switches.assistant_chat_row_shown(today_iso_stockholm()), True),
  }
