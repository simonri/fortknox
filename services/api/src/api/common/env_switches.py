"""The src/lib/env/*-switch.ts reads the dashboard layout makes, gathered for api.web_shell (dashboard context and nav
rollouts). The ports are platform.api.10's modules under api.common.switches; each reads the process environment
through settings.
"""

from api.common.switches.agent_picture_switch import is_agent_picture_enabled
from api.common.switches.assistant_chat_switch import (
  assistant_chat_enabled,
  assistant_chat_enabled_for,
  assistant_chat_row_shown,
  assistant_chat_until,
)
from api.common.switches.bolaget_switch import is_bolaget_enabled, is_bolaget_registers_enabled
from api.common.switches.booking_screen_switch import is_booking_screen_enabled
from api.common.switches.commitments_switch import commitments_enabled_for
from api.common.switches.company_questions_switch import is_company_questions_enabled

__all__ = [
  "assistant_chat_enabled",
  "assistant_chat_enabled_for",
  "assistant_chat_row_shown",
  "assistant_chat_until",
  "commitments_enabled_for",
  "is_agent_picture_enabled",
  "is_bolaget_enabled",
  "is_bolaget_registers_enabled",
  "is_booking_screen_enabled",
  "is_company_questions_enabled",
]
