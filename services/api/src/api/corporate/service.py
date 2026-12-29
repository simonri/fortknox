"""Corporate (Bolaget) services, as other modules call them."""

from typing import Any

from api.common.commitments_switch import commitments_enabled_for
from api.common.port_stub import PortStub
from api.corporate.roles import load_roles as load_roles
from api.corporate.share_register import create_share_class as create_share_class
from api.corporate.share_register import load_share_capital_reconciliation as load_share_capital_reconciliation


async def load_register_note_texts(session: Any, company_id: Any, balance_date: str) -> Any:
  """src/lib/commitments/disclosures.ts loadRegisterNoteTexts: what the registers in Avtal och åtaganden say in the
  årsredovisning on a balance date (annual_report.register_disclosures.RegisterDisclosureTexts), None outside the Bolaget
  rollout or when nothing is registered. Stub (PLAN 4.10) behind the rollout switch, needed by closing.api.02."""
  if not commitments_enabled_for(str(company_id)):
    return None
  raise PortStub("src/lib/commitments/disclosures.ts:loadRegisterNoteTexts")
