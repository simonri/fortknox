"""The public start-company skill (skills/accounted-start-company/SKILL.md, public_api.package.12), which the formation page
hands the founder for their own AI assistant. The folder keeps the skill's name: assistants install a skill by it."""

from typing import Final

from api.common.port_stub import PortStub

SKILL_DIR: Final = "accounted-start-company"


def read_start_company_skill() -> bytes:
  """The skill's SKILL.md. Stub (PLAN 4.10): public_api.package.12 ships the file."""
  raise PortStub("skills/accounted-start-company/SKILL.md")
