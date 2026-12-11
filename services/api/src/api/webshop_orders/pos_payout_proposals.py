"""The till's clearing proposals for a card payout (src/lib/pos-sales/payout-proposals.ts).

Typed stub (RULINGS 1): the proposer's id and module at f55bc8614, its propose a PortStub. Needed by platform.api.09
(api.common.composition.clearing_proposals); webshops.api.06 ports the file.
"""

from api.common.port_stub import port_stub_callable
from api.transactions.clearing_proposals import ClearingProposer

POS_PAYOUT_PROPOSER = ClearingProposer(
  id="pos-payouts",
  module="pos",
  propose=port_stub_callable("src/lib/pos-sales/payout-proposals.ts:posPayoutProposer"),
)
