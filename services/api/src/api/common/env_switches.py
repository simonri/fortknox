"""Stubs of Accounted's src/lib/env/*-switch.ts (platform.api.10) that the dashboard layout reads (PLAN 4.10).

Each keeps the TS signature (the `env` parameter is the process environment, which Fortknox reads through settings)
and raises PortStub until platform.api.10 ports it. The dashboard context (api.web_shell.dashboard, needed by
web_shell.delta.01) answers each one's default meanwhile: the rollouts off, the built-in chat on (it is on unless
switched off).
"""

from api.common.port_stub import PortStub


def is_booking_screen_enabled(company_id: str | None) -> bool:
  """src/lib/env/booking-screen-switch.ts isBookingScreenEnabled: BOOKING_SCREEN_COMPANY_IDS ('*' or ids)."""
  raise PortStub("src/lib/env/booking-screen-switch.ts:isBookingScreenEnabled")


def assistant_chat_enabled() -> bool:
  """src/lib/env/assistant-chat-switch.ts assistantChatEnabled: ASSISTANT_CHAT_ENABLED, on unless switched off."""
  raise PortStub("src/lib/env/assistant-chat-switch.ts:assistantChatEnabled")


def assistant_chat_enabled_for(company_id: str | None, today: str) -> bool:
  """src/lib/env/assistant-chat-switch.ts assistantChatEnabledFor: the chat for one company (ASSISTANT_CHAT_COMPANY_IDS
  keep it while it is switched off)."""
  raise PortStub("src/lib/env/assistant-chat-switch.ts:assistantChatEnabledFor")


def assistant_chat_until() -> str | None:
  """src/lib/env/assistant-chat-switch.ts assistantChatUntil: the announced last day of the chat, or None."""
  raise PortStub("src/lib/env/assistant-chat-switch.ts:assistantChatUntil")


def assistant_chat_row_shown(today: str) -> bool:
  """src/lib/env/assistant-chat-switch.ts assistantChatRowShown: the Chatt menu row, there until the chat is gone for
  every company."""
  raise PortStub("src/lib/env/assistant-chat-switch.ts:assistantChatRowShown")


def is_bolaget_enabled(company_id: str | None) -> bool:
  """src/lib/env/bolaget-switch.ts isBolagetEnabled: BOLAGET_COMPANY_IDS."""
  raise PortStub("src/lib/env/bolaget-switch.ts:isBolagetEnabled")


def is_bolaget_registers_enabled(company_id: str | None) -> bool:
  """src/lib/env/bolaget-switch.ts isBolagetRegistersEnabled: BOLAGET_REGISTERS_COMPANY_IDS or the Bolaget rollout."""
  raise PortStub("src/lib/env/bolaget-switch.ts:isBolagetRegistersEnabled")


def commitments_enabled_for(company_id: str | None) -> bool:
  """src/lib/env/commitments-switch.ts commitmentsEnabledFor: Avtal och åtaganden (the Bolaget rollout)."""
  raise PortStub("src/lib/env/commitments-switch.ts:commitmentsEnabledFor")


def is_company_questions_enabled(company_id: str | None) -> bool:
  """src/lib/env/company-questions-switch.ts isCompanyQuestionsEnabled: COMPANY_QUESTIONS_COMPANY_IDS."""
  raise PortStub("src/lib/env/company-questions-switch.ts:isCompanyQuestionsEnabled")


def is_agent_picture_enabled(company_id: str | None) -> bool:
  """src/lib/env/agent-picture-switch.ts isAgentPictureEnabled: AGENT_PICTURE_COMPANY_IDS."""
  raise PortStub("src/lib/env/agent-picture-switch.ts:isAgentPictureEnabled")
