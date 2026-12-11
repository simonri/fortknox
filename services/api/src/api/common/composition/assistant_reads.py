"""The assistant's stored reads as the bank rows' proposals ask for them (port of src/lib/composition/assistant-reads.ts;
contract api.transactions.assistant_reads). The answer lives with the agent block."""

from api.agent.bank_reads import BANK_ASSISTANT_READS
from api.transactions.assistant_reads import AssistantReads

ASSISTANT_READS: AssistantReads = BANK_ASSISTANT_READS
