"""The ways an invoice can go out, in the recommended order (lib/invoices/send-order.ts, invoicing.api.26).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv).
"""

from typing import Literal, get_args

type SendOrderWay = Literal["peppol", "kivra", "billo", "email"]
SEND_ORDER_WAYS: tuple[SendOrderWay, ...] = get_args(SendOrderWay.__value__)
