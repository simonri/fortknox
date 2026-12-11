"""The assistant's stored reads as the bank rows' proposals ask for them (src/lib/agent/categorize/bank-reads.ts).

Typed stub (RULINGS 1), needed by platform.api.09 (api.common.composition.assistant_reads); agent.api.16 ports it.
"""

from api.common.port_stub import port_stub_callable
from api.transactions.assistant_reads import AssistantReads

_SOURCE = "src/lib/agent/categorize/bank-reads.ts:bankAssistantReads"

BANK_ASSISTANT_READS = AssistantReads(
  load=port_stub_callable(_SOURCE),
  is_fresh=port_stub_callable(_SOURCE),
  proposal=port_stub_callable(_SOURCE),
)
