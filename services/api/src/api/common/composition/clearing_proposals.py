"""The clearing proposers the bank rows' proposals ask, in this order (port of src/lib/composition/clearing-proposals.ts;
contract api.transactions.clearing_proposals). Each lives with the block whose records it reads."""

from api.transactions.clearing_proposals import ClearingProposer
from api.webshop_orders.pos_payout_proposals import POS_PAYOUT_PROPOSER

CLEARING_PROPOSERS: tuple[ClearingProposer, ...] = (POS_PAYOUT_PROPOSER,)
